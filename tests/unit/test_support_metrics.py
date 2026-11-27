"""Support analytics edge cases (SPEC §18): reopens, priority changes, automation vs human
transitions, moved tickets, missing history, the Waiting pause and both reopen policies."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.analytics.metrics import (
    Event,
    IssueHistory,
    SlaPolicy,
    aggregate,
    load_policy,
    summarize,
    ticket_metrics,
)
from app.analytics.sync import classify_author
from app.integrations.jsm.base import ChangelogItem

# Monday 2026-11-02 10:00 New York time = 15:00 UTC (business hours 09:00-17:00 for providers).
T0 = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def ev(minute: float, field: str, to: str | None, author: str = "agent",
       frm: str | None = None) -> Event:  # fmt: skip
    return Event(field, frm, to, author, at(minute))


def history(events: list[Event], *, queue: str = "Provider Support", priority: str = "P2",
            status: str = "Resolved") -> IssueHistory:  # fmt: skip
    return IssueHistory("CRED-1", T0, None, status, priority, queue, False, events)


def base(mode: str = "auto") -> list[Event]:
    return [
        ev(0, "status", "Open", "customer"),
        ev(1, "AI mode", mode, "creddesk"),
        ev(1, "Request intent", "app_status", "creddesk"),
        ev(1, "priority", "Medium", "creddesk"),
        ev(3, "comment.public", "public reply", "creddesk"),
    ]


@pytest.fixture
def policy() -> SlaPolicy:
    return load_policy()


def test_simple_ticket(policy: SlaPolicy) -> None:
    m = ticket_metrics(
        history(
            [
                *base(),
                ev(30, "status", "In progress", frm="Open"),
                ev(120, "status", "Resolved", frm="In progress"),
            ]
        ),
        policy,
    )
    assert m.mode == "auto"
    assert m.intent == "app_status"
    assert m.priority == "P2"
    assert m.first_response_min == pytest.approx(3)
    assert m.first_response_met is True
    assert m.resolution_min == pytest.approx(120)
    assert m.resolution_met is True
    assert m.reopens == 0


def test_waiting_for_customer_pauses_the_clock(policy: SlaPolicy) -> None:
    m = ticket_metrics(
        history(
            [
                *base(),
                ev(10, "status", "Waiting for customer", frm="Open"),
                ev(70, "status", "In progress", "automation", frm="Waiting for customer"),
                ev(100, "status", "Resolved", frm="In progress"),
            ]
        ),
        policy,
    )
    assert m.resolution_min == pytest.approx(40)
    assert m.time_in_status_h["Waiting for customer"] == pytest.approx(1.0)


def test_multiple_reopens_continue_vs_restart() -> None:
    events = [
        *base(),
        ev(60, "status", "Resolved", frm="Open"),
        ev(120, "status", "In progress", "customer", frm="Resolved"),
        ev(150, "status", "Resolved", frm="In progress"),
        ev(200, "status", "In progress", "customer", frm="Resolved"),
        ev(230, "status", "Resolved", frm="In progress"),
    ]
    cont = ticket_metrics(history(events), load_policy(reopen_policy="continue"))
    restart = ticket_metrics(history(events), load_policy(reopen_policy="restart"))
    assert cont.reopens == restart.reopens == 2
    # continue: 60 + 30 + 30 active minutes (time spent Resolved is not counted)
    assert cont.resolution_min == pytest.approx(120)
    # restart: only the last cycle
    assert restart.resolution_min == pytest.approx(30)
    agg = aggregate([cont])
    assert agg["reopen_rate"]["value"] == 1.0
    assert agg["reopen_distribution"] == {"2": 1}


def test_priority_change_uses_current_goal_and_records_both(policy: SlaPolicy) -> None:
    events = [
        *base(),
        ev(5, "priority", "High", "agent", frm="Medium"),
        ev(90, "status", "Resolved", frm="Open"),
    ]
    m = ticket_metrics(history(events), policy)
    assert (m.initial_priority, m.priority, m.priority_changed) == ("P2", "P1", True)
    assert m.resolution_met is True  # 90 <= P1 goal 480
    late = ticket_metrics(history([*events[:-1], ev(1500, "status", "Resolved", frm="Open")]),
                          policy)  # fmt: skip
    # 540 business minutes: over the P1 goal (480), under the P2 one (1440)
    assert late.resolution_met is False


def test_automation_transitions_are_not_handoffs_or_responses(policy: SlaPolicy) -> None:
    events = [
        ev(0, "status", "Open", "customer"),
        ev(1, "assignee", "Avery", "automation"),
        ev(2, "assignee", "Blake", "automation", frm="Avery"),
        ev(4, "comment.public", "auto ack", "automation"),
        ev(5, "assignee", "Casey", "agent", frm="Blake"),
        ev(40, "comment.public", "agent reply", "agent"),
        ev(60, "status", "Resolved", "automation", frm="Open"),
    ]
    m = ticket_metrics(history(events), policy)
    assert m.handoffs == 1
    assert m.first_response_min == pytest.approx(40)
    assert m.mode == "human_only"
    assert m.resolved is True


def test_moved_between_projects_is_ignored_for_timing(policy: SlaPolicy) -> None:
    events = [*base(), ev(90, "status", "Resolved", frm="Open")]
    plain = ticket_metrics(history(events), policy)
    moved = ticket_metrics(
        history([*events, ev(50, "project", "CRED", frm="OTHER"), ev(50, "Key", "CRED-1",
                                                                       frm="OTHER-9")]),
        policy,
    )  # fmt: skip
    assert moved.moved is True
    assert moved.resolution_min == plain.resolution_min


def test_missing_history_is_excluded_from_rates(policy: SlaPolicy) -> None:
    empty = ticket_metrics(history([]), policy)
    full = ticket_metrics(history([*base(), ev(90, "status", "Resolved", frm="Open")]), policy)
    assert empty.missing_history is True
    agg = aggregate([empty, full])
    assert agg["tickets"] == 2
    assert agg["missing_history"] == 1
    assert agg["resolution_attainment"]["n"] == 1


def test_jsm_sla_used_when_no_public_comment(policy: SlaPolicy) -> None:
    h = history([ev(0, "status", "Open", "customer")], status="In progress")
    h.sla_first_response = {"breached": True}
    m = ticket_metrics(h, policy)
    assert m.first_response_met is False
    assert m.sla_source == "jsm"


def test_p0_uses_calendar_minutes(policy: SlaPolicy) -> None:
    # Created Friday 16:00 NY; resolved Monday 10:00: calendar minutes for P0.
    friday = datetime(2026, 11, 6, 21, 0, tzinfo=UTC)
    events = [
        Event("status", None, "Open", "customer", friday),
        Event("priority", None, "Highest", "agent", friday),
        Event("status", "Open", "Resolved", "agent", friday + timedelta(hours=65)),
    ]
    m = ticket_metrics(IssueHistory("CRED-2", friday, None, "Resolved", "P0", None, False, events),
                       policy)  # fmt: skip
    assert m.priority == "P0"
    assert m.resolution_min == pytest.approx(65 * 60)
    assert m.resolution_met is False


def test_summarize_splits_by_mode() -> None:
    policy = load_policy()
    auto = ticket_metrics(history([*base("auto"), ev(60, "status", "Resolved", frm="Open")]),
                          policy)  # fmt: skip
    esc = ticket_metrics(history([*base("escalate"), ev(60, "status", "Resolved", frm="Open")]),
                         policy)  # fmt: skip
    out = summarize([auto, esc])
    assert set(out["by_mode"]) == {"auto", "escalate"}
    assert out["overall"]["escalation_rate"]["value"] == 0.5
    lo, hi = out["overall"]["escalation_rate"]["ci"]
    assert lo < 0.5 < hi


def test_classify_author() -> None:
    def item(account: str, kind: str | None) -> ChangelogItem:
        return ChangelogItem(
            history_id="1",
            field="status",
            from_value=None,
            to_value="x",
            author_account_id=account,
            author_account_type=kind,
            at=T0,
        )

    assert classify_author(item("me", "atlassian"), self_account_id="me",
                           reporter_account_id="r") == "creddesk"  # fmt: skip
    assert classify_author(item("r", "atlassian"), self_account_id="me",
                           reporter_account_id="r") == "customer"  # fmt: skip
    assert classify_author(item("c", "customer"), self_account_id="me",
                           reporter_account_id=None) == "customer"  # fmt: skip
    assert classify_author(item("", None), self_account_id="me",
                           reporter_account_id=None) == "automation"  # fmt: skip
    assert classify_author(item("bot", "app"), self_account_id="me",
                           reporter_account_id=None) == "automation"  # fmt: skip
    assert classify_author(item("a", "atlassian"), self_account_id="me",
                           reporter_account_id="r") == "agent"  # fmt: skip
