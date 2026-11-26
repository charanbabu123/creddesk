"""Simulated ticket histories (SPEC §7.3): deterministic, consistent and inside the configured
metric ranges."""

from __future__ import annotations

import itertools
from collections import defaultdict

import pytest

from seeds.credentialing import build_world
from seeds.histories import (
    HistoryEvent,
    HistorySimulator,
    Snapshot,
    check_ranges,
    compute_metrics,
    load_params,
)
from seeds.npi import NppesChecker
from seeds.ticket_plan import Planner, TicketSeed

DEMO = [f"demo.person{i}@example.test" for i in range(1, 6)]


@pytest.fixture(scope="module")
def seeds() -> list[TicketSeed]:
    return Planner(build_world(42, DEMO, NppesChecker(offline=True)), 42).plan()


@pytest.fixture(scope="module")
def simulated(seeds: list[TicketSeed]) -> tuple[list[HistoryEvent], list[Snapshot]]:
    return HistorySimulator(42).simulate(seeds)


def test_metrics_land_inside_the_configured_ranges(
    simulated: tuple[list[HistoryEvent], list[Snapshot]],
) -> None:
    events, snapshots = simulated
    metrics = compute_metrics(events, snapshots)
    assert metrics["simulated"] is True
    assert check_ranges(metrics) == [], metrics


def test_same_seed_same_histories(
    seeds: list[TicketSeed], simulated: tuple[list[HistoryEvent], list[Snapshot]]
) -> None:
    again, _ = HistorySimulator(42).simulate(seeds[:50])
    first = [e for e in simulated[0] if e.ticket_key in {s.key for s in seeds[:50]}]
    assert [e.model_dump() for e in again] == [e.model_dump() for e in first]


def test_every_event_is_simulated_ordered_and_well_formed(
    simulated: tuple[list[HistoryEvent], list[Snapshot]],
) -> None:
    events, snapshots = simulated
    by_ticket: dict[str, list[HistoryEvent]] = defaultdict(list)
    for e in events:
        assert e.simulated is True
        assert e.at.tzinfo is not None
        by_ticket[e.ticket_key].append(e)
    assert len(by_ticket) == len(snapshots) == 800
    for key, evs in by_ticket.items():
        times = [e.at for e in evs]
        assert times == sorted(times), key
        assert evs[0].field == "status"
        assert evs[0].to_value == "Open"
        statuses = [e for e in evs if e.field == "status"]
        assert statuses[-1].to_value == "Resolved"
        for a, b in itertools.pairwise(statuses):
            assert b.from_value == a.to_value, key
        assert len({e.history_id for e in evs}) == len(evs)


def test_suggested_p0_is_never_set_by_creddesk(
    seeds: list[TicketSeed], simulated: tuple[list[HistoryEvent], list[Snapshot]]
) -> None:
    events, _ = simulated
    for e in events:
        if e.field == "priority" and e.author_type == "creddesk":
            assert e.to_value != "Highest"
    p0 = {s.key for s in seeds if s.labels.p0_suggested}
    confirmed = {
        e.ticket_key
        for e in events
        if e.field == "priority" and e.to_value == "Highest" and e.author_type == "agent"
    }
    assert confirmed <= p0
    assert confirmed


def test_reopens_come_from_customer_comments_via_automation(
    simulated: tuple[list[HistoryEvent], list[Snapshot]],
) -> None:
    events, snapshots = simulated
    reopen_events = [e for e in events if e.field == "status" and e.from_value == "Resolved"]
    assert reopen_events
    assert {e.author_type for e in reopen_events} == {"automation"}
    assert sum(s.reopen_count for s in snapshots) == len(reopen_events)


def test_overrides_correct_ai_values_to_the_label(
    seeds: list[TicketSeed], simulated: tuple[list[HistoryEvent], list[Snapshot]]
) -> None:
    labels = {s.key: s.labels for s in seeds}
    for e in simulated[0]:
        if e.author_type == "agent" and e.field in ("intent", "component", "root_cause"):
            assert e.to_value == getattr(labels[e.ticket_key], e.field)
            assert e.from_value != e.to_value


def test_out_of_range_metrics_are_reported() -> None:
    params = load_params()
    metrics = {
        "reopen_rate": 0.5,
        "first_response_attainment": 0.9,
        "resolution_attainment": 0.9,
        "median_turnaround_business_hours": 10,
        "escalation_rate": 0.1,
        "override_rate": {"intent": 0.08, "component": 0.1, "root_cause": 0.2},
    }
    assert check_ranges(metrics, params) == ["reopen_rate=0.500 outside [0.05, 0.12]"]
