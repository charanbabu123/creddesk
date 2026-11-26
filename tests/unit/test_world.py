"""The synthetic credentialing world: determinism, NPIs, demo identities and consistency.

Seed 42 rebuilds offline from the committed NPPES cache (no network)."""

from __future__ import annotations

import itertools
import json

import pytest

from seeds.constants import PLANS
from seeds.credentialing import (
    AMBIGUOUS_ADMIN_ID,
    AMBIGUOUS_PRACTITIONER_IDS,
    DEMO_ADMIN_ID,
    DEMO_PRACTITIONER_IDS,
    World,
    build_world,
)
from seeds.npi import CACHE_PATH, AllAbsentChecker, NppesChecker, is_valid_npi

DEMO = [f"demo.person{i}@example.test" for i in range(1, 6)]


@pytest.fixture(scope="module")
def world() -> World:
    return build_world(42, DEMO, NppesChecker(offline=True))


def test_same_seed_reproduces_the_same_world(world: World) -> None:
    again = build_world(42, DEMO, NppesChecker(offline=True))
    assert again.to_json() == world.to_json()


def test_a_different_seed_gives_a_different_world(world: World) -> None:
    other = build_world(43, DEMO, AllAbsentChecker())
    assert other.to_json() != world.to_json()


def test_demo_emails_change_only_demo_email_fields(world: World) -> None:
    other_demo = [f"someone.else{i}@example.test" for i in range(1, 6)]
    other = build_world(42, other_demo, NppesChecker(offline=True))
    a = json.loads(world.to_json())
    b = json.loads(other.to_json())
    for rows in (a["practitioners"], b["practitioners"], a["admins"], b["admins"]):
        for row in rows:
            if row["demo"]:
                row["email"] = "<demo>"
    assert a == b


def test_npis_are_valid_unique_and_confirmed_absent_from_nppes(world: World) -> None:
    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))["checked"]
    npis = [p.npi for p in world.practitioners]
    assert len(set(npis)) == len(npis)
    for npi in npis:
        assert is_valid_npi(npi)
        assert cache[npi]["exists"] is False


def test_demo_identities(world: World) -> None:
    demo_practitioners = [p for p in world.practitioners if p.demo]
    assert [p.id for p in demo_practitioners] == list(DEMO_PRACTITIONER_IDS)
    assert [p.email for p in demo_practitioners] == DEMO[:4]
    admin = world.admin_by_id[DEMO_ADMIN_ID]
    assert admin.demo
    assert admin.email == DEMO[4]
    assert {1, 2} <= set(world.linked_practitioners[DEMO_ADMIN_ID])
    assert [a.id for a in world.admins if a.demo] == [DEMO_ADMIN_ID]
    assert world.latest_application(1).status == "missing_information"
    plans = {
        p.plan_name: p.status for p in world.plans_by_application[world.latest_application(2).id]
    }
    assert plans == {"Contoso Health": "effective", "Northwind Medicare Advantage": "pending"}


def test_reserved_domains_only(world: World) -> None:
    for p in world.practitioners:
        assert p.demo or p.email.endswith("@example.com")
    for a in world.admins:
        assert a.demo or a.email.endswith(".example.org")
    for crm in world.crm_accounts:
        assert crm.domain.endswith(".example.com")
    assert {c.org for c in world.crm_accounts} >= set(PLANS)
    assert len(world.crm_accounts) == 25
    assert {c.tier for c in world.crm_accounts} == {"enterprise", "mid_market", "standard"}


def test_ambiguous_admin_links_two_practitioners_with_one_name(world: World) -> None:
    a, b = (world.practitioner_by_id[i] for i in AMBIGUOUS_PRACTITIONER_IDS)
    assert a.full_name == b.full_name
    assert a.npi != b.npi
    assert set(AMBIGUOUS_PRACTITIONER_IDS) <= set(world.linked_practitioners[AMBIGUOUS_ADMIN_ID])


def test_admins_link_between_2_and_15_practitioners(world: World) -> None:
    for admin in world.admins:
        assert 2 <= len(world.linked_practitioners[admin.id]) <= 15


def test_status_history_ends_at_the_current_status(world: World) -> None:
    history: dict[str, list[tuple[str | None, str]]] = {}
    times: dict[str, list[object]] = {}
    for change in world.status_history:
        history.setdefault(change.application_id, []).append((change.from_status, change.to_status))
        times.setdefault(change.application_id, []).append(change.at)
    for app in world.applications:
        steps = history[app.id]
        assert steps[0] == (None, "draft")
        assert steps[-1][1] == app.status
        for (_, to), (frm, _) in itertools.pairwise(steps):
            assert frm == to
        assert times[app.id] == sorted(times[app.id])  # type: ignore[type-var]
        assert times[app.id][-1] == app.status_changed_at
        assert app.created_at <= app.status_changed_at <= world.meta.anchor


def test_plans_match_the_application_status(world: World) -> None:
    pending_only = {
        "draft",
        "submitted",
        "in_verification",
        "missing_information",
        "committee_review",
    }
    for app in world.applications:
        plans = world.plans_by_application[app.id]
        statuses = {p.status for p in plans}
        if app.status in pending_only:
            assert statuses == {"pending"}
        elif app.status == "effective":
            assert "effective" in statuses
        elif app.status in ("denied", "withdrawn"):
            assert statuses == {app.status}
        for plan in plans:
            assert (plan.effective_date is not None) <= (plan.status in ("effective", "approved"))


def test_open_items_exist_exactly_for_missing_information(world: World) -> None:
    for app in world.applications:
        assert bool(world.open_items(app.id)) == (app.status == "missing_information")
