"""Support analytics from the Jira changelog (SPEC §18).

Per ticket: reopens, first response, SLA attainment (first response and resolution), turnaround
in business hours, time in status, handoffs and escalation; aggregated overall and split by AI
mode (auto / draft / escalate / human_only), priority, intent and pod, with Wilson 95% intervals
on every rate.

SLA rules (config/assumptions.yaml `sla`, all ASSUMPTIONS):
- business-hours calendars per pod (provider or client); P0 uses calendar minutes;
- the clock pauses in the pause statuses ("Waiting for customer");
- priority changes: the CURRENT (final) priority's goal applies; the initial and final levels are
  both recorded on the ticket;
- reopens: `continue` (default) resumes the same clock and does not count the time spent resolved;
  `restart` measures only the last cycle (reopen -> final resolution);
- automation transitions count for status timing but never as handoffs; first response needs a
  public comment by an agent or CredDesk (customer and automation comments don't count).

Tickets with no history are counted in `missing_history` and left out of every rate. Ticket moves
between projects (`project`/`Key` changelog items) are ignored for timing. Simulated histories are
reported separately from live tickets, never mixed.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from sqlalchemy import Engine, select

from app.analytics.business_hours import BusinessCalendar
from app.db.models import JiraChangelog, JiraIssueSnapshot
from evals.stats import wilson

ASSUMPTIONS_PATH = Path(__file__).resolve().parents[2] / "config" / "assumptions.yaml"
RESOLVED_STATUSES = frozenset({"resolved", "closed", "done", "canceled", "cancelled"})
LEVELS = {"Highest": "P0", "High": "P1", "Medium": "P2", "Low": "P3"}
FIELD_ALIASES = {
    "request intent": "intent",
    "product area": "product_area",
    "requester persona": "persona",
    "product component": "component",
    "root cause": "root_cause",
    "resolution code": "resolution_code",
    "ai mode": "ai_mode",
    "customer tier": "customer_tier",
    "ai confidence": "ai_confidence",
}
IGNORED_FIELDS = frozenset({"project", "key", "workflow"})
Mode = Literal["auto", "draft", "escalate", "human_only"]
SPLITS = ("mode", "priority", "intent", "pod")


def canonical_field(name: str) -> str:
    lowered = name.strip().lower()
    return FIELD_ALIASES.get(lowered, lowered)


def level_of(value: str | None) -> str | None:
    if value is None:
        return None
    return LEVELS.get(value, value if value in {"P0", "P1", "P2", "P3"} else None)


@dataclass(frozen=True)
class SlaPolicy:
    first_response: dict[str, float]
    resolution: dict[str, float]
    calendar_levels: frozenset[str]
    reopen_policy: Literal["continue", "restart"]
    pause_statuses: frozenset[str]
    provider: BusinessCalendar
    client: BusinessCalendar
    client_queues: frozenset[str]

    def calendar_for(self, queue: str | None) -> BusinessCalendar:
        return self.client if queue in self.client_queues else self.provider


def _calendar(spec: dict[str, Any]) -> BusinessCalendar:
    return BusinessCalendar.from_config(
        spec["timezone"], spec["start"], spec["end"], list(spec["workdays"])
    )


@lru_cache(maxsize=4)
def load_policy(path: Path = ASSUMPTIONS_PATH, reopen_policy: str | None = None) -> SlaPolicy:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))["sla"]
    policy = reopen_policy or data.get("reopen_policy", "continue")
    if policy not in ("continue", "restart"):
        raise ValueError(f"unknown reopen policy {policy!r}")
    reopen: Literal["continue", "restart"] = "restart" if policy == "restart" else "continue"
    return SlaPolicy(
        first_response={k: float(v) for k, v in data["first_response"].items()},
        resolution={k: float(v) for k, v in data["resolution"].items()},
        calendar_levels=frozenset(data.get("calendar_minutes_for", [])),
        reopen_policy=reopen,
        pause_statuses=frozenset(s.lower() for s in data.get("pause_statuses", [])),
        provider=_calendar(data["calendars"]["provider"]),
        client=_calendar(data["calendars"]["client"]),
        client_queues=frozenset(data.get("client_queues", [])),
    )


@dataclass(frozen=True)
class Event:
    field: str
    from_value: str | None
    to_value: str | None
    author_type: str
    at: datetime


@dataclass
class IssueHistory:
    key: str
    created_at: datetime
    resolved_at: datetime | None
    status: str | None
    priority: str | None
    queue: str | None
    simulated: bool
    events: list[Event] = field(default_factory=list)
    sla_first_response: dict[str, Any] | None = None
    sla_resolution: dict[str, Any] | None = None


@dataclass
class TicketMetrics:
    key: str
    simulated: bool
    mode: Mode
    intent: str | None
    pod: str | None
    initial_priority: str
    priority: str
    priority_changed: bool
    resolved: bool
    reopens: int
    handoffs: int
    escalated: bool
    missing_history: bool = False
    moved: bool = False
    first_response_min: float | None = None
    first_response_met: bool | None = None
    resolution_min: float | None = None
    resolution_met: bool | None = None
    turnaround_bh: float | None = None
    time_in_status_h: dict[str, float] = field(default_factory=dict)
    sla_source: Literal["computed", "jsm", "none"] = "computed"


def _minutes(
    policy: SlaPolicy, level: str, cal: BusinessCalendar, a: datetime, b: datetime
) -> float:
    if b <= a:
        return 0.0
    if level in policy.calendar_levels:
        return (b - a).total_seconds() / 60
    return cal.minutes_between(a, b)


def ticket_metrics(h: IssueHistory, policy: SlaPolicy) -> TicketMetrics:
    events = sorted(
        (e for e in h.events if canonical_field(e.field) not in IGNORED_FIELDS), key=lambda e: e.at
    )
    moved = any(canonical_field(e.field) in {"project", "key"} for e in h.events)
    by_field: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        by_field[canonical_field(e.field)].append(e)

    mode_events = [e for e in by_field["ai_mode"] if e.to_value]
    mode_value = mode_events[-1].to_value if mode_events else None
    mode: Mode = mode_value if mode_value in ("auto", "draft", "escalate") else "human_only"  # type: ignore[assignment]
    intents = [e.to_value for e in by_field["intent"] if e.to_value]
    priorities = [e for e in by_field["priority"] if level_of(e.to_value)]
    initial = level_of(priorities[0].to_value) if priorities else level_of(h.priority)
    final = level_of(priorities[-1].to_value) if priorities else level_of(h.priority)
    initial = initial or "P3"
    final = final or initial
    escalated = mode == "escalate" or any(
        (e.to_value or "").lower() == "escalations" for e in by_field["queue"]
    )
    handoffs = sum(
        1
        for e in by_field["assignee"]
        if e.from_value is not None and e.author_type != "automation"
    ) + sum(1 for e in by_field["queue"] if e.from_value is not None and e.author_type == "agent")
    status_events = by_field["status"]
    final_status = (status_events[-1].to_value if status_events else h.status) or ""
    resolved = final_status.lower() in RESOLVED_STATUSES
    m = TicketMetrics(
        key=h.key,
        simulated=h.simulated,
        mode=mode,
        intent=intents[-1] if intents else None,
        pod=h.queue,
        initial_priority=initial,
        priority=final,
        priority_changed=initial != final,
        resolved=resolved,
        reopens=0,
        handoffs=handoffs,
        escalated=escalated,
        moved=moved,
    )
    if not events:
        m.missing_history = True
        m.sla_source = "none"
        return m

    cal = policy.calendar_for(h.queue)
    created = min(h.created_at, events[0].at)
    # Walk the status timeline.
    current = "open"
    since = created
    paused = 0.0
    resolved_time = 0.0
    time_in: dict[str, float] = defaultdict(float)
    resolve_moments: list[datetime] = []
    last_reopen: datetime | None = None
    paused_after_reopen = 0.0
    for e in status_events:
        status = (e.to_value or "").strip()
        lowered = status.lower()
        time_in[current] += (e.at - since).total_seconds() / 3600
        span = _minutes(policy, final, cal, since, e.at)
        if current.lower() in policy.pause_statuses:
            paused += span
            if last_reopen is not None:
                paused_after_reopen += span
        if current.lower() in RESOLVED_STATUSES:
            resolved_time += span
            if lowered not in RESOLVED_STATUSES:
                m.reopens += 1
                last_reopen = e.at
                paused_after_reopen = 0.0
        if lowered in RESOLVED_STATUSES and current.lower() not in RESOLVED_STATUSES:
            resolve_moments.append(e.at)
        current, since = status or current, e.at
    m.time_in_status_h = {k: round(v, 3) for k, v in time_in.items() if v > 0}

    public = [
        e
        for e in by_field["comment.public"]
        if e.author_type in ("agent", "creddesk") and e.at >= created
    ]
    if public:
        m.first_response_min = _minutes(policy, final, cal, created, public[0].at)
        m.first_response_met = m.first_response_min <= policy.first_response[final]
    elif h.sla_first_response is not None:
        m.first_response_met = not bool(h.sla_first_response.get("breached"))
        m.sla_source = "jsm"

    if resolved and resolve_moments:
        end = resolve_moments[-1]
        if policy.reopen_policy == "restart" and last_reopen is not None:
            active = _minutes(policy, final, cal, last_reopen, end) - paused_after_reopen
        else:
            active = _minutes(policy, final, cal, created, end) - paused - resolved_time
        m.resolution_min = max(0.0, active)
        m.resolution_met = m.resolution_min <= policy.resolution[final]
        m.turnaround_bh = cal.minutes_between(created, end) / 60
    elif h.sla_resolution is not None:
        m.resolution_met = not bool(h.sla_resolution.get("breached"))
        m.sla_source = "jsm"
    return m


# ----------------------------------------------------------------------------- aggregation


def rate(
    items: Sequence[TicketMetrics], pred: Callable[[TicketMetrics], bool | None]
) -> dict[str, Any]:
    values = [v for v in (pred(i) for i in items) if v is not None]
    n = len(values)
    k = sum(1 for v in values if v)
    lo, hi = wilson(k, n)
    return {
        "value": round(k / n, 4) if n else None,
        "successes": k,
        "n": n,
        "ci": [round(lo, 4), round(hi, 4)] if n else None,
    }


def _quantile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


def aggregate(items: Sequence[TicketMetrics]) -> dict[str, Any]:
    usable = [i for i in items if not i.missing_history]
    turnaround = [i.turnaround_bh for i in usable if i.turnaround_bh is not None]
    first = [i.first_response_min for i in usable if i.first_response_min is not None]
    statuses: dict[str, list[float]] = defaultdict(list)
    for i in usable:
        for status, hours in i.time_in_status_h.items():
            statuses[status].append(hours)
    reopen_dist = Counter(min(i.reopens, 3) for i in usable)
    return {
        "tickets": len(items),
        "missing_history": len(items) - len(usable),
        "reopen_rate": rate(usable, lambda i: i.reopens > 0 if i.resolved else None),
        "reopen_distribution": {
            ("3+" if k == 3 else str(k)): v for k, v in sorted(reopen_dist.items())
        },
        "first_response_attainment": rate(usable, lambda i: i.first_response_met),
        "resolution_attainment": rate(usable, lambda i: i.resolution_met),
        "escalation_rate": rate(usable, lambda i: i.escalated),
        "priority_changed_rate": rate(usable, lambda i: i.priority_changed),
        "turnaround_business_hours": {
            "median": _round(_quantile(turnaround, 0.5)),
            "p90": _round(_quantile(turnaround, 0.9)),
            "n": len(turnaround),
        },
        "first_response_minutes": {
            "median": _round(_quantile(first, 0.5)),
            "p90": _round(_quantile(first, 0.9)),
            "n": len(first),
        },
        "handoffs_per_ticket": _round(statistics.fmean([i.handoffs for i in usable]))
        if usable
        else None,
        "time_in_status_median_hours": {
            s: _round(_quantile(v, 0.5)) for s, v in sorted(statuses.items())
        },
    }


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def summarize(items: Sequence[TicketMetrics]) -> dict[str, Any]:
    out: dict[str, Any] = {"overall": aggregate(items)}
    for split in SPLITS:
        groups: dict[str, list[TicketMetrics]] = defaultdict(list)
        for i in items:
            groups[str(getattr(i, split) or "unknown")].append(i)
        out[f"by_{split}"] = {k: aggregate(v) for k, v in sorted(groups.items())}
    return out


# ------------------------------------------------------------------------------- DB loading


def load_histories(engine: Engine, *, simulated: bool) -> list[IssueHistory]:
    with engine.connect() as conn:
        snaps = conn.execute(
            select(
                JiraIssueSnapshot.ticket_key,
                JiraIssueSnapshot.created_at,
                JiraIssueSnapshot.resolved_at,
                JiraIssueSnapshot.status,
                JiraIssueSnapshot.priority,
                JiraIssueSnapshot.queue,
                JiraIssueSnapshot.simulated,
                JiraIssueSnapshot.sla_first_response,
                JiraIssueSnapshot.sla_resolution,
            ).where(JiraIssueSnapshot.simulated.is_(simulated))
        ).all()
        rows = conn.execute(
            select(
                JiraChangelog.ticket_key,
                JiraChangelog.field,
                JiraChangelog.from_value,
                JiraChangelog.to_value,
                JiraChangelog.author_type,
                JiraChangelog.at,
            ).where(JiraChangelog.simulated.is_(simulated))
        ).all()
    events: dict[str, list[Event]] = defaultdict(list)
    for r in rows:
        events[r[0]].append(Event(r[1], r[2], r[3], r[4], r[5]))
    return [
        IssueHistory(
            key=s.ticket_key,
            created_at=s.created_at,
            resolved_at=s.resolved_at,
            status=s.status,
            priority=s.priority,
            queue=s.queue,
            simulated=s.simulated,
            events=events.get(s.ticket_key, []),
            sla_first_response=s.sla_first_response,
            sla_resolution=s.sla_resolution,
        )
        for s in snaps
    ]


def compute(
    histories: Iterable[IssueHistory], policy: SlaPolicy | None = None
) -> list[TicketMetrics]:
    policy = policy or load_policy()
    return [ticket_metrics(h, policy) for h in histories]


def reconcile(
    items: Sequence[TicketMetrics], histories: Sequence[IssueHistory]
) -> list[dict[str, Any]]:
    """Computed resolution attainment vs JSM's own SLA state on live tickets (differences only)."""
    by_key = {h.key: h for h in histories}
    diffs: list[dict[str, Any]] = []
    for m in items:
        h = by_key.get(m.key)
        if h is None or m.simulated or m.sla_source != "computed":
            continue
        for name, computed, jsm in (
            ("first_response", m.first_response_met, h.sla_first_response),
            ("resolution", m.resolution_met, h.sla_resolution),
        ):
            if computed is None or jsm is None:
                continue
            jsm_met = not bool(jsm.get("breached"))
            if jsm_met != computed:
                diffs.append(
                    {
                        "ticket_key": m.key,
                        "metric": name,
                        "computed_met": computed,
                        "jsm_met": jsm_met,
                    }
                )
    return diffs


def support_report(engine: Engine, policy: SlaPolicy | None = None) -> dict[str, Any]:
    """Live and simulated analytics, reported side by side and never mixed."""
    policy = policy or load_policy()
    report: dict[str, Any] = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "policy": {"reopen_policy": policy.reopen_policy, "label": "assumption"},
    }
    for label, flag in (("live", False), ("simulated", True)):
        histories = load_histories(engine, simulated=flag)
        items = compute(histories, policy)
        section: dict[str, Any] = {
            "data_label": "simulated" if flag else "measured",
            **summarize(items),
        }
        if not flag:
            section["sla_reconciliation"] = reconcile(items, histories)
        report[label] = section
    return report
