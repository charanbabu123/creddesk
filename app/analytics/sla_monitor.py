"""SLA monitor (SPEC §10): reads JSM's native SLA state of open sandbox tickets and posts one Slack
alert per ticket + SLA metric + cycle + alert kind (breach, or within SLA_WARN_MINUTES of one).

JSM owns the SLA timers; CredDesk only reads them. The cycle number is the ticket's reopen count
from the synced changelog, so a reopened ticket's new cycle can alert again. Alerts never include
ticket text, only the key, the SLA name and the remaining time.

Runs as worker job kind `sla_monitor`; each run schedules the next one SLA_MONITOR_INTERVAL_S later
(idempotency key per time slot, so concurrent workers never double-schedule).
CLI: `uv run python -m app.analytics.sla_monitor [--once] [--schedule]`
"""

from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import Engine, func, or_, select

from app.core.alerts import Alerter
from app.core.settings import Settings
from app.db.models import JiraChangelog, JiraIssueSnapshot, Ticket
from app.integrations.jsm.base import JSMClient
from app.queue.queue import Job, enqueue
from app.queue.registry import register

log = logging.getLogger(__name__)

JOB_KIND = "sla_monitor"
CLOSED = ("resolved", "closed", "done", "canceled", "cancelled")
AlertKind = Literal["breach", "warning"]


@dataclass
class SlaAlert:
    ticket_key: str
    metric: str
    kind: AlertKind
    cycle: int
    remaining_minutes: float | None


@dataclass
class SlaReport:
    checked: int = 0
    alerts: list[SlaAlert] = field(default_factory=list)
    posted: int = 0
    errors: int = 0


def open_ticket_keys(engine: Engine, project_key: str) -> list[str]:
    """Open sandbox tickets CredDesk knows about (tickets table + live snapshots)."""
    prefix = f"{project_key}-%"
    with engine.connect() as conn:
        from_tickets = conn.execute(
            select(Ticket.key).where(
                Ticket.source == "jsm",
                Ticket.key.like(prefix),
                or_(Ticket.jsm_status.is_(None), func.lower(Ticket.jsm_status).not_in(CLOSED)),
            )
        ).scalars()
        from_snapshots = conn.execute(
            select(JiraIssueSnapshot.ticket_key).where(
                JiraIssueSnapshot.simulated.is_(False),
                JiraIssueSnapshot.ticket_key.like(prefix),
                JiraIssueSnapshot.resolved_at.is_(None),
                or_(
                    JiraIssueSnapshot.status.is_(None),
                    func.lower(JiraIssueSnapshot.status).not_in(CLOSED),
                ),
            )
        ).scalars()
        return sorted(set(from_tickets) | set(from_snapshots))


def cycle_of(engine: Engine, ticket_key: str) -> int:
    """SLA cycle = number of reopens seen in the synced changelog (0 for the first cycle)."""
    with engine.connect() as conn:
        count = conn.execute(
            select(func.count())
            .select_from(JiraChangelog)
            .where(
                JiraChangelog.ticket_key == ticket_key,
                JiraChangelog.field == "status",
                func.lower(JiraChangelog.from_value).in_(CLOSED),
                or_(
                    JiraChangelog.to_value.is_(None),
                    func.lower(JiraChangelog.to_value).not_in(CLOSED),
                ),
            )
        ).scalar_one()
    return int(count)


def check_slas(
    engine: Engine,
    client: JSMClient,
    alerter: Alerter,
    *,
    project_key: str,
    warn_minutes: int,
) -> SlaReport:
    report = SlaReport()
    for key in open_ticket_keys(engine, project_key):
        report.checked += 1
        try:
            states = client.sla_states(key)
        except Exception:
            report.errors += 1
            log.warning("could not read SLA state", extra={"ticket_key": key})
            continue
        cycle: int | None = None
        for state in states:
            kind: AlertKind | None = None
            remaining = None if state.remaining_ms is None else state.remaining_ms / 60000
            if state.breached:
                kind = "breach"
            elif not state.paused and remaining is not None and remaining <= warn_minutes:
                kind = "warning"
            if kind is None:
                continue
            if cycle is None:
                cycle = cycle_of(engine, key)
            alert = SlaAlert(key, state.metric, kind, cycle, remaining)
            report.alerts.append(alert)
            if alerter.alert_once(f"sla:{key}:{state.metric}:{cycle}:{kind}", _alert_text(alert)):
                report.posted += 1
    log.info(
        "sla monitor run",
        extra={"checked": report.checked, "alerts": len(report.alerts), "posted": report.posted},
    )
    return report


def _alert_text(alert: SlaAlert) -> str:
    if alert.kind == "breach":
        return f":red_circle: SLA breached on {alert.ticket_key}: {alert.metric}."
    minutes = 0 if alert.remaining_minutes is None else max(0, round(alert.remaining_minutes))
    return (
        f":warning: SLA at risk on {alert.ticket_key}: {alert.metric} "
        f"breaches in about {minutes} min."
    )


# ------------------------------------------------------------------------------ worker job

Deps = tuple[Engine, JSMClient, Alerter, Settings]
_deps_factory: Callable[[], Deps] | None = None


def set_deps_factory(factory: Callable[[], Deps] | None) -> None:
    """Tests (and the worker bootstrap) can inject the engine, JSM client and alerter."""
    global _deps_factory
    _deps_factory = factory


def _default_deps() -> Deps:
    from app.core.settings import get_settings
    from app.db.session import get_engine
    from app.integrations.jsm.client import build_jsm_client
    from app.integrations.slack.client import build_slack_client

    settings = get_settings()
    engine = get_engine(settings.database_url)
    alerter = Alerter(build_slack_client(settings.slack_webhook_url.get_secret_value()), engine)
    return engine, build_jsm_client(settings), alerter, settings


def schedule_next(engine: Engine, interval_s: int, now: float | None = None) -> int:
    slot = int((now if now is not None else time.time()) // interval_s) + 1
    return enqueue(
        engine, JOB_KIND, {"slot": slot}, f"{JOB_KIND}:{slot}", delay_s=float(interval_s)
    )


@register(JOB_KIND)
def handle_sla_monitor(job: Job) -> None:
    engine, client, alerter, settings = (_deps_factory or _default_deps)()
    try:
        check_slas(
            engine,
            client,
            alerter,
            project_key=settings.jsm_project_key,
            warn_minutes=settings.sla_warn_minutes,
        )
    finally:
        schedule_next(engine, settings.sla_monitor_interval_s)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CredDesk SLA monitor (SPEC §10)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--once", action="store_true", help="check open tickets now")
    group.add_argument("--schedule", action="store_true", help="enqueue the first worker job")
    args = parser.parse_args(argv)

    from app.core.logging import configure_logging

    configure_logging()
    engine, client, alerter, settings = _default_deps()
    if args.schedule:
        job_id = enqueue(
            engine,
            JOB_KIND,
            {"slot": "bootstrap"},
            f"{JOB_KIND}:bootstrap:{datetime.now(UTC):%Y%m%d%H%M}",
        )
        print(f"scheduled sla_monitor job {job_id}")
        return 0
    report = check_slas(
        engine,
        client,
        alerter,
        project_key=settings.jsm_project_key,
        warn_minutes=settings.sla_warn_minutes,
    )
    print(f"checked {report.checked}, alerts {len(report.alerts)}, posted {report.posted}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
