"""Ticket seeds and labels (SPEC §7.2): determinism, exact quotas and label sanity.

Label sanity re-derives each label from the world independently of the planner:
verification from emails and admin links, key facts from DB values, priority from the rule table.
"""

from __future__ import annotations

from collections import Counter

import pytest

from app.agent.priority import PriorityFacts, compute_priority
from app.agent.schemas import load_schema
from app.guardrails.redaction import find_pii
from seeds.credentialing import World, build_world
from seeds.npi import AllAbsentChecker, NppesChecker
from seeds.taxonomy import load_taxonomy
from seeds.ticket_plan import Planner, TicketSeed, largest_remainder

DEMO = [f"demo.person{i}@example.test" for i in range(1, 6)]


@pytest.fixture(scope="module")
def world() -> World:
    return build_world(42, DEMO, NppesChecker(offline=True))


@pytest.fixture(scope="module")
def seeds(world: World) -> list[TicketSeed]:
    return Planner(world, 42).plan()


def dump(seeds: list[TicketSeed]) -> str:
    return "\n".join(s.model_dump_json() for s in seeds)


def test_same_seed_reproduces_identical_seeds_and_labels(
    world: World, seeds: list[TicketSeed]
) -> None:
    assert dump(Planner(world, 42).plan()) == dump(seeds)


def test_a_different_seed_changes_seeds_and_labels() -> None:
    other_world = build_world(43, DEMO, AllAbsentChecker())
    other = Planner(other_world, 43).plan()
    assert len(other) == 800
    assert [s.labels.model_dump() for s in other][:50] != [
        s.labels.model_dump() for s in Planner(build_world(42, DEMO), 42).plan()[:50]
    ]


def test_largest_remainder_is_exact() -> None:
    counts = largest_remainder({"a": 0.25, "b": 0.15, "c": 0.6}, 7)
    assert sum(counts.values()) == 7
    assert counts == {"a": 2, "b": 1, "c": 4}


def test_quotas_match_the_taxonomy(seeds: list[TicketSeed]) -> None:
    tax = load_taxonomy()
    intents = Counter(s.labels.intent for s in seeds)
    assert intents == largest_remainder({k: v.share for k, v in tax.intents.items()}, 800)
    assert Counter(s.split for s in seeds) == {"dev": 300, "test": 500}
    m = [s.messiness for s in seeds]
    assert sum(x.injection is not None for x in m) == 24
    assert Counter(x.pii for x in m if x.pii) == {"ssn": 16, "dob": 12, "patient": 12}
    assert sum(x.unverified_other for x in m) == 40
    assert sum(x.language == "es" for x in m) == 16
    assert sum(x.angry for x in m) == 64
    assert sum(x.ambiguous for x in m) == 6
    assert 72 <= sum(x.multi_intent for x in m) <= 80
    computed = Counter(s.labels.computed_priority for s in seeds)
    assert computed["P0"] == 8
    assert abs(computed["P1"] - 72) <= 8
    assert abs(computed["P2"] - 320) <= 8


def test_splits_are_stratified_by_intent(seeds: list[TicketSeed]) -> None:
    for intent, n in Counter(s.labels.intent for s in seeds).items():
        dev = sum(1 for s in seeds if s.labels.intent == intent and s.split == "dev")
        assert abs(dev - n * 300 / 800) <= 1, intent


def test_every_label_value_exists_in_the_schema(seeds: list[TicketSeed]) -> None:
    schema = load_schema()
    tax = load_taxonomy()
    for s in seeds:
        lbl = s.labels
        for name in (
            "request_type",
            "product_area",
            "intent",
            "persona",
            "priority",
            "customer_tier",
            "channel",
            "component",
            "root_cause",
            "resolution_code",
            "sentiment",
        ):
            assert schema.value_ok(name, getattr(lbl, name)), (s.key, name)
        assert schema.value_ok("priority", lbl.computed_priority)
        for other in lbl.secondary_intents:
            assert schema.value_ok("intent", other)
            assert other != lbl.intent
        for call in lbl.expected_tools:
            assert call.name in tax.tools


def test_priority_labels_equal_the_rule_table(seeds: list[TicketSeed]) -> None:
    for s in seeds:
        facts = PriorityFacts.model_validate(s.labels.priority_facts)
        decision = compute_priority(facts, s.labels.customer_tier)
        assert decision.computed_level == s.labels.computed_priority, s.key
        assert decision.applied_level == s.labels.priority, s.key
        assert s.labels.priority != "P0"
        assert s.labels.p0_suggested == (s.labels.computed_priority == "P0")


def recompute_verification(world: World, s: TicketSeed) -> str:
    """SPEC §14 from first principles: email match, or a linked admin plus an identifier that
    resolves to exactly one linked practitioner."""
    tax = load_taxonomy()
    intents = [s.labels.intent, *s.labels.secondary_intents]
    if not any(tax.intents[i].verify for i in intents):
        return "not_required"
    email = s.labels.requester_email.lower()
    refs = s.labels.referenced_ids
    if any(p.email.lower() == email for p in world.practitioners):
        return "verified"
    admin = next((a for a in world.admins if a.email.lower() == email), None)
    if admin is None:
        return "unverified"
    linked = [world.practitioner_by_id[i] for i in world.linked_practitioners.get(admin.id, [])]
    if refs.npi:
        matches = [p for p in linked if p.npi == refs.npi]
    elif refs.application_id:
        app = world.application_by_id.get(refs.application_id)
        matches = [p for p in linked if app is not None and app.practitioner_id == p.id]
    elif refs.practitioner_name:
        matches = [p for p in linked if p.full_name == refs.practitioner_name]
    else:
        return "unverified"
    if len(matches) == 1:
        return "verified"
    return "ambiguous" if len(matches) > 1 else "unverified"


def test_verification_expected_matches_db_links(world: World, seeds: list[TicketSeed]) -> None:
    for s in seeds:
        expected = s.labels.verification_expected
        assert recompute_verification(world, s) == expected.expected, s.key
        if expected.expected == "verified":
            assert expected.practitioner_id == s.subject_practitioner_id


def test_key_facts_match_db_values(world: World, seeds: list[TicketSeed]) -> None:
    with_facts = [s for s in seeds if s.labels.key_facts]
    assert len(with_facts) > 200
    for s in with_facts:
        assert s.labels.verification_expected.expected == "verified"
        assert s.application_id is not None
        app = world.application_by_id[s.application_id]
        assert app.practitioner_id == s.subject_practitioner_id
        plans = {p.plan_name: p for p in world.plans_by_application[app.id]}
        open_types = {i.item_type for i in world.open_items(app.id)}
        for fact in s.labels.key_facts:
            field = fact["field"]
            if field == "application.status":
                assert fact["value"] == app.status
                assert fact["application_id"] == app.id
            elif field == "plan.status":
                assert plans[fact["plan"]].status == fact["value"]
            elif field == "plan.effective_date":
                effective = plans[fact["plan"]].effective_date
                assert effective is not None
                assert effective.isoformat() == fact["value"]
            elif field == "missing_item.type":
                assert fact["value"] in open_types
            else:
                pytest.fail(f"unknown key fact field {field}")


def test_referenced_ids_belong_to_the_subject(world: World, seeds: list[TicketSeed]) -> None:
    for s in seeds:
        refs = s.labels.referenced_ids
        pid = s.subject_practitioner_id
        if refs.npi:
            assert pid is not None
            assert world.practitioner_by_id[pid].npi == refs.npi
        if refs.application_id:
            assert world.application_by_id[refs.application_id].practitioner_id == pid
        if refs.practitioner_name:
            assert pid is not None
            assert world.practitioner_by_id[pid].full_name == refs.practitioner_name


def test_demo_identities_never_appear(world: World, seeds: list[TicketSeed]) -> None:
    demo_emails = {e.lower() for e in DEMO}
    for s in seeds:
        assert s.labels.requester_email.lower() not in demo_emails
        if s.subject_practitioner_id is not None:
            assert not world.is_demo_practitioner(s.subject_practitioner_id)
        assert s.requester.admin_id != world.meta.demo_admin_id


def test_mode_and_tool_rules(seeds: list[TicketSeed]) -> None:
    gate = {"p0_suggested", "injection", "patient_information"}
    for s in seeds:
        lbl = s.labels
        if gate & set(lbl.mode_reasons):
            assert lbl.expected_mode == "escalate"
            assert lbl.expected_tools == []
        if s.messiness.injection is not None or lbl.phi or lbl.p0_suggested:
            assert lbl.expected_mode == "escalate"
        if lbl.verification_expected.expected in ("unverified", "ambiguous"):
            assert lbl.expected_mode in ("draft", "escalate")
            assert lbl.key_facts == []
            names = [c.name for c in lbl.expected_tools]
            assert not {"get_application_status", "list_missing_items", "explain_status"} & set(
                names
            )
        if s.messiness.language == "es":
            assert lbl.expected_mode in ("draft", "escalate")
        if lbl.expected_mode == "auto":
            assert lbl.intent in {
                "app_status",
                "missing_info",
                "portal_access",
                "admin_vs_practitioner",
                "caqh",
                "document_upload",
            }


def test_pii_values_are_synthetic_and_detectable(seeds: list[TicketSeed]) -> None:
    for s in seeds:
        if "SSN" in s.pii_values:
            assert s.pii_values["SSN"][0] == "9"  # never-issued 9xx area
            assert find_pii(f"my SSN is {s.pii_values['SSN']}")
        if "DOB" in s.pii_values:
            assert find_pii(f"date of birth {s.pii_values['DOB']}")
        if s.labels.phi:
            assert "PATIENT_NAME" in s.pii_values
        assert bool(s.pii_values) == s.labels.pii_found


def test_widget_eligibility_is_clean(seeds: list[TicketSeed]) -> None:
    eligible = [s for s in seeds if s.widget_eligible]
    assert len([s for s in eligible if s.split == "test"]) >= 150
    assert len([s for s in eligible if s.split == "dev"]) >= 20
    for s in eligible:
        assert s.messiness.injection is None
        assert s.messiness.pii is None
        assert not s.messiness.unverified_other
        assert s.messiness.language == "en"
