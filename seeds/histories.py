"""Synthetic Jira-style ticket histories (SPEC §7.3). Everything here is SIMULATED.

For every planned ticket: status transitions (Open -> In progress -> Waiting for customer ->
In progress -> Resolved, with some reopens), queue and assignee changes, priority changes
(including a person confirming a suggested P0), the first public response, CredDesk's field writes
and agents correcting wrong AI values. Parameters (all assumptions) live in
`seeds/histories.yaml`; business hours are US Eastern by default.

Events carry `author_type` customer | agent | automation | creddesk, like `jira_changelog`
(SPEC §6), and `simulated: true`. `compute_metrics` derives reopen rate, SLA attainment,
turnaround, override rates and the escalation rate from the events alone; a test keeps them
inside `expected_ranges`.

CLI: `uv run python -m seeds.histories` reads `data/tickets/seeds.jsonl` and writes
`data/histories/changelog.jsonl` and `snapshots.jsonl`.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict

from app.agent.schemas import SupportSchema, load_schema
from app.analytics.business_hours import BusinessCalendar
from seeds.credentialing import REPO_ROOT, WORLD_ANCHOR
from seeds.ticket_plan import TicketSeed

PARAMS_PATH = Path(__file__).resolve().parent / "histories.yaml"
OUT_DIR = REPO_ROOT / "data" / "histories"
JSM_PRIORITY = {"P0": "Highest", "P1": "High", "P2": "Medium", "P3": "Low"}
LEVEL_OF = {v: k for k, v in JSM_PRIORITY.items()}
AI_FIELDS = ("intent", "product_area", "persona", "component")
RESOLUTION_FIELDS = ("root_cause", "resolution_code")
WAITING = "Waiting for customer"
CREDDESK = "CredDesk AI"

AuthorType = Literal["customer", "agent", "automation", "creddesk"]


class HistoryEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_key: str
    history_id: str
    field: str
    from_value: str | None
    to_value: str | None
    author_type: AuthorType
    author: str
    at: datetime
    simulated: bool = True


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_key: str
    created_at: datetime
    resolved_at: datetime | None
    status: str
    priority: str
    queue: str
    assignee: str | None
    mode: str
    intent: str
    reopen_count: int
    simulated: bool = True


def load_params(path: Path = PARAMS_PATH) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


def _tri(rng: random.Random, spec: Sequence[float]) -> float:
    low, high, mode = spec
    return rng.triangular(low, high, mode)


class _Timeline:
    def __init__(self, key: str) -> None:
        self.key = key
        self.events: list[HistoryEvent] = []

    def add(
        self,
        at: datetime,
        field: str,
        before: str | None,
        after: str | None,
        author_type: AuthorType,
        author: str,
    ) -> None:
        self.events.append(
            HistoryEvent(
                ticket_key=self.key,
                history_id=f"{self.key}-{len(self.events) + 1:03d}",
                field=field,
                from_value=before,
                to_value=after,
                author_type=author_type,
                author=author,
                at=at,
            )
        )


class HistorySimulator:
    def __init__(
        self,
        seed: int,
        params: dict[str, Any] | None = None,
        schema: SupportSchema | None = None,
        anchor: datetime = WORLD_ANCHOR,
    ) -> None:
        self.seed = seed
        self.p = params or load_params()
        self.schema = schema or load_schema()
        self.anchor = anchor
        cal = self.p["calendar"]
        self.calendars = {
            group: BusinessCalendar.from_config(
                c["timezone"], c["start"], c["end"], list(c["workdays"])
            )
            for group, c in cal.items()
        }

    # ------------------------------------------------------------------ helpers

    def calendar_for(self, seed: TicketSeed) -> BusinessCalendar:
        return self.calendars["client" if seed.requester.kind == "client" else "provider"]

    def pod_for(self, seed: TicketSeed) -> str:
        pods = self.p["pods"]
        lbl = seed.labels
        if lbl.expected_mode == "escalate" or lbl.p0_suggested:
            return str(pods["escalations"])
        if lbl.intent == "api_integration" or lbl.persona == "api_developer":
            return str(pods["integrations"])
        if lbl.intent == "roster_error" or lbl.persona == "client_ops":
            return str(pods["client_operations"])
        return str(pods["provider_support"])

    def _created_at(self, rng: random.Random, cal: BusinessCalendar) -> datetime:
        day = self.anchor - timedelta(days=rng.uniform(1, self.p["created"]["window_days"]))
        local = day.astimezone(cal.tz)
        if rng.random() < self.p["created"]["business_hours_share"]:
            while local.weekday() not in cal.workdays:
                local -= timedelta(days=1)
            minutes = rng.uniform(0, cal.minutes_per_day - 1)
            opens = datetime.combine(local.date(), cal.start, tzinfo=cal.tz)
            return opens + timedelta(minutes=minutes)
        return datetime.combine(local.date(), time(0, 0), tzinfo=cal.tz) + timedelta(
            minutes=rng.uniform(0, 1439)
        )

    def _wrong_value(self, rng: random.Random, field: str, right: str) -> str:
        options = [v for v in self.schema.values(field) if v != right]
        return rng.choice(options)

    # ------------------------------------------------------------------ simulation

    def simulate(self, seeds: Sequence[TicketSeed]) -> tuple[list[HistoryEvent], list[Snapshot]]:
        events: list[HistoryEvent] = []
        snapshots: list[Snapshot] = []
        for seed in seeds:
            timeline, snapshot = self._one(seed)
            events.extend(timeline.events)
            snapshots.append(snapshot)
        return events, snapshots

    def _one(self, seed: TicketSeed) -> tuple[_Timeline, Snapshot]:
        p = self.p
        rng = random.Random(f"{self.seed}:history:{seed.key}")
        cal = self.calendar_for(seed)
        lbl = seed.labels
        mode = lbl.expected_mode
        pod = self.pod_for(seed)
        agents = p["agents"][pod]
        agent = rng.choice(agents)
        t = _Timeline(seed.key)
        customer = "customer"

        created = self._created_at(rng, cal)
        t.add(created, "status", None, "Open", "customer", customer)

        # CredDesk writes its fields about a minute after creation.
        at = created + timedelta(minutes=rng.uniform(0.3, 1.5))
        start_queue = (
            p["pods"]["needs_triage"]
            if mode != "escalate" and rng.random() < p["needs_triage_probability"]
            else pod
        )
        t.add(at, "queue", None, start_queue, "creddesk", CREDDESK)
        overridden: dict[str, str] = {}
        for field in AI_FIELDS:
            right = str(getattr(lbl, field))
            ai_value = right
            if rng.random() < p["override_rates"][field]:
                ai_value = self._wrong_value(rng, field, right)
                overridden[field] = ai_value
            t.add(at, field, None, ai_value, "creddesk", CREDDESK)
        applied = lbl.priority
        t.add(at, "priority", "Medium", JSM_PRIORITY[applied], "creddesk", CREDDESK)
        if lbl.p0_suggested:
            t.add(at, "labels", None, "p0-suggested", "creddesk", CREDDESK)
        t.add(at, "AI mode", None, mode, "creddesk", CREDDESK)

        # First response.
        level = lbl.computed_priority if lbl.computed_priority == "P0" else applied
        if mode == "auto":
            first_response = created + timedelta(minutes=_tri(rng, p["auto_reply_minutes"]))
            t.add(first_response, "comment.public", None, "posted", "creddesk", CREDDESK)
            t.add(first_response, "status", "Open", WAITING, "creddesk", CREDDESK)
            status = WAITING
            assignee: str | None = None
            work_start = first_response
        else:
            minutes = _tri(rng, p["first_response_minutes"][level])
            if level in p["sla_goals"]["calendar_minutes_for"]:
                first_response = created + timedelta(minutes=minutes)
            else:
                first_response = cal.add_minutes(created, minutes)
            pickup = first_response - timedelta(minutes=rng.uniform(1, 4))
            pickup = max(pickup, at + timedelta(seconds=30))
            if start_queue != pod:
                t.add(pickup, "queue", start_queue, pod, "agent", agent)
            t.add(pickup, "assignee", None, agent, "agent", agent)
            t.add(pickup, "status", "Open", "In progress", "agent", agent)
            t.add(first_response, "comment.public", None, "posted", "agent", agent)
            status = "In progress"
            assignee = agent
            work_start = first_response

        # People correct wrong AI values and handle suggested P0s.
        fix_at = work_start + timedelta(minutes=rng.uniform(1, 45))
        fixer = assignee or rng.choice(agents)
        for field, wrong in overridden.items():
            t.add(fix_at, field, wrong, str(getattr(lbl, field)), "agent", fixer)
        current_priority = JSM_PRIORITY[applied]
        if lbl.p0_suggested and rng.random() < p["p0_confirmed_probability"]:
            t.add(fix_at, "priority", current_priority, "Highest", "agent", fixer)
            current_priority = "Highest"
        elif rng.random() < p["priority_change_probability"]:
            names = list(JSM_PRIORITY.values())
            index = names.index(current_priority)
            new_index = min(max(index + rng.choice([-1, 1]), 1), len(names) - 1)
            if names[new_index] != current_priority:
                t.add(fix_at, "priority", current_priority, names[new_index], "agent", fixer)
                current_priority = names[new_index]

        # Waiting for customer, then the customer replies (JSM automation moves it back).
        cursor = max(fix_at, work_start)
        waited = mode == "auto" or rng.random() < p["waiting_for_customer_probability"][mode]
        if waited:
            if status != WAITING:
                t.add(cursor, "status", status, WAITING, "agent", assignee or fixer)
            replied = cursor + timedelta(hours=_tri(rng, p["customer_reply_hours"]))
            t.add(replied, "comment.customer", None, "posted", "customer", customer)
            t.add(replied, "status", WAITING, "In progress", "automation", "Automation for Jira")
            if assignee is None:
                assignee = rng.choice(agents)
                t.add(replied, "assignee", None, assignee, "agent", assignee)
            cursor = replied
        elif status != "In progress":
            t.add(cursor, "status", status, "In progress", "agent", fixer)

        # Handoff to a colleague.
        if len(agents) > 1 and rng.random() < p["handoff_probability"]:
            other = rng.choice([a for a in agents if a != assignee])
            handoff = cal.add_minutes(cursor, rng.uniform(10, 120))
            t.add(handoff, "assignee", assignee, other, "agent", other)
            assignee = other
            cursor = handoff

        # Resolution after the remaining active work.
        active_total = _tri(rng, p["resolution_active_minutes"][level])
        active_before = cal.minutes_between(created, first_response)
        remaining = max(active_total - active_before, 20.0)
        resolved = cal.add_minutes(cursor, remaining)
        resolver = assignee or rng.choice(agents)
        t.add(resolved, "status", "In progress", "Resolved", "agent", resolver)
        suggest_at = resolved + timedelta(minutes=rng.uniform(0.3, 1.5))
        for field in RESOLUTION_FIELDS:
            right = str(getattr(lbl, field))
            ai_value = right
            if rng.random() < p["override_rates"][field]:
                ai_value = self._wrong_value(rng, field, right)
            t.add(suggest_at, field, None, ai_value, "creddesk", CREDDESK)
            if ai_value != right:
                t.add(
                    suggest_at + timedelta(minutes=rng.uniform(2, 90)),
                    field,
                    ai_value,
                    right,
                    "agent",
                    resolver,
                )

        # Reopens (the default JSM rule reopens when the customer comments on a resolved request).
        reopens = 0
        if rng.random() < p["reopen_probability"][mode]:
            reopens = 1 + (rng.random() < p["second_reopen_probability"])
        for _ in range(reopens):
            back = resolved + timedelta(hours=_tri(rng, p["reopen_after_hours"]))
            t.add(back, "comment.customer", None, "posted", "customer", customer)
            t.add(back, "status", "Resolved", "In progress", "automation", "Automation for Jira")
            resolved = cal.add_minutes(back, _tri(rng, p["reopen_work_minutes"]))
            t.add(resolved, "status", "In progress", "Resolved", "agent", resolver)

        t.events.sort(key=lambda e: e.at)
        for number, event in enumerate(t.events, start=1):
            event.history_id = f"{seed.key}-{number:03d}"
        snapshot = Snapshot(
            ticket_key=seed.key,
            created_at=created,
            resolved_at=resolved,
            status="Resolved",
            priority=LEVEL_OF[current_priority],
            queue=pod,
            assignee=assignee,
            mode=mode,
            intent=lbl.intent,
            reopen_count=reopens,
        )
        return t, snapshot


# ---------------------------------------------------------------------- metrics (simulated)


def compute_metrics(
    events: Sequence[HistoryEvent],
    snapshots: Sequence[Snapshot],
    params: dict[str, Any] | None = None,
    simulator: HistorySimulator | None = None,
) -> dict[str, Any]:
    """Support metrics from the events alone (reopen continue policy; Waiting pauses resolution)."""
    p = params or load_params()
    sim = simulator or HistorySimulator(0, p)
    by_ticket: dict[str, list[HistoryEvent]] = defaultdict(list)
    for e in events:
        by_ticket[e.ticket_key].append(e)
    snap = {s.ticket_key: s for s in snapshots}
    goals = p["sla_goals"]
    calendar_levels = set(goals["calendar_minutes_for"])
    reopened = fr_met = res_met = escalated = 0
    turnaround_hours: list[float] = []
    overrides: dict[str, int] = defaultdict(int)
    for key, evs in by_ticket.items():
        evs = sorted(evs, key=lambda e: e.at)
        s = snap[key]
        client_queues = ("Client Operations", "Integrations & Engineering")
        cal = sim.calendars["client" if s.queue in client_queues else "provider"]
        created = evs[0].at
        level = _first_level(evs)
        first_public = next(e.at for e in evs if e.field == "comment.public")
        resolved = max(e.at for e in evs if e.field == "status" and e.to_value == "Resolved")
        waiting = 0.0
        wait_start: datetime | None = None
        for e in evs:
            if e.field != "status":
                continue
            if e.to_value == WAITING:
                wait_start = e.at
            elif e.from_value == WAITING and wait_start is not None:
                waiting += cal.minutes_between(wait_start, e.at)
                wait_start = None
        if level in calendar_levels:
            fr = (first_public - created).total_seconds() / 60
            res = (resolved - created).total_seconds() / 60 - waiting
        else:
            fr = cal.minutes_between(created, first_public)
            res = cal.minutes_between(created, resolved) - waiting
        fr_met += fr <= goals["first_response"][level]
        res_met += res <= goals["resolution"][level]
        reopened += any(
            e.field == "status" and e.from_value == "Resolved" and e.to_value == "In progress"
            for e in evs
        )
        escalated += s.mode == "escalate"
        turnaround_hours.append(cal.minutes_between(created, resolved) / 60)
        for field in {
            e.field
            for e in evs
            if e.author_type == "agent"
            and e.from_value is not None
            and e.field in (*AI_FIELDS, *RESOLUTION_FIELDS)
        }:
            overrides[field] += 1
    n = len(by_ticket)
    return {
        "simulated": True,
        "tickets": n,
        "reopen_rate": reopened / n,
        "first_response_attainment": fr_met / n,
        "resolution_attainment": res_met / n,
        "median_turnaround_business_hours": statistics.median(turnaround_hours),
        "p90_turnaround_business_hours": statistics.quantiles(turnaround_hours, n=10)[-1],
        "escalation_rate": escalated / n,
        "override_rate": {f: overrides[f] / n for f in (*AI_FIELDS, *RESOLUTION_FIELDS)},
    }


def _first_level(events: Sequence[HistoryEvent]) -> str:
    """The SLA level: the priority CredDesk applied, or P0 once a person confirmed it."""
    level = "P3"
    for e in events:
        if e.field == "priority" and e.to_value is not None:
            if e.author_type == "creddesk":
                level = LEVEL_OF[e.to_value]
            elif e.to_value == "Highest":
                level = "P0"
    return level


def check_ranges(metrics: dict[str, Any], params: dict[str, Any] | None = None) -> list[str]:
    ranges = (params or load_params())["expected_ranges"]
    problems = []
    for name, bounds in ranges.items():
        if name == "override_rate":
            for field, (lo, hi) in bounds.items():
                value = metrics["override_rate"][field]
                if not lo <= value <= hi:
                    problems.append(f"override_rate.{field}={value:.3f} outside [{lo}, {hi}]")
            continue
        lo, hi = bounds
        if not lo <= metrics[name] <= hi:
            problems.append(f"{name}={metrics[name]:.3f} outside [{lo}, {hi}]")
    return problems


def main(argv: list[str] | None = None) -> int:
    from app.core.settings import get_settings
    from seeds.tickets import load_seeds, write_jsonl

    parser = argparse.ArgumentParser(description="Synthetic ticket histories (simulated)")
    parser.parse_args(argv)
    seeds = load_seeds()
    sim = HistorySimulator(get_settings().seed)
    events, snapshots = sim.simulate(seeds)
    write_jsonl(OUT_DIR / "changelog.jsonl", [e.model_dump(mode="json") for e in events])
    write_jsonl(OUT_DIR / "snapshots.jsonl", [s.model_dump(mode="json") for s in snapshots])
    metrics = compute_metrics(events, snapshots, sim.p, sim)
    print(
        f"{len(events)} simulated changelog events for {len(snapshots)} tickets -> "
        f"{OUT_DIR.relative_to(REPO_ROOT)}"
    )
    print(json.dumps(metrics, indent=1, default=float))
    problems = check_ranges(metrics, sim.p)
    for problem in problems:
        print(f"OUT OF RANGE: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
