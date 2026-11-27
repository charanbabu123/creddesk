"""Operational checks and alerts (Phase H): queue health, failures, uncertain writes, LLM errors,
auto-reply spikes and database size.

Three ways to run the same checks (docs/OPERATIONS.md, "Monitoring and alerts"):
- a worker job (`ops_monitor`) that re-schedules itself every OPS_MONITOR_INTERVAL_S and posts a
  deduplicated Slack alert (one per check per hour) when a check fails:
  `uv run python -m app.ops.monitor --schedule` once, after the worker is up;
- `GET /admin/ops/status` (admin key): computed by the API on request, so it still works when the
  worker is down; a stalled worker shows up there as a growing, aging backlog;
- `uv run python -m app.ops.monitor --once` (prints JSON; exit 1 when any check fails).

Every threshold is an operational assumption, labeled as such in the output, and tunable via
settings. Checks read Postgres only: no LLM, JSM or Slack call is needed to evaluate them.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import Engine, text

from app.queue.queue import Job, enqueue
from app.queue.registry import register

log = logging.getLogger(__name__)

JOB_KIND = "ops_monitor"


@dataclass(frozen=True)
class Thresholds:
    """Operational assumptions; tune per deployment."""

    backlog_count: int = 200  # due jobs waiting
    backlog_age_s: int = 900  # oldest due job waiting longer than this
    stale_running_s: int = 900  # a job "running" this long: its worker probably died
    dead_per_hour: int = 1  # any dead-lettered job is worth a look
    unknown_actions: int = 1  # any JSM write with an unknown outcome needs a person
    llm_error_rate: float = 0.25  # over the last 15 minutes, with at least 8 calls
    llm_min_calls: int = 8
    auto_spike_ratio: float = 2.0  # last hour's live auto-reply share vs the 7-day share
    auto_min_runs: int = 10
    db_size_mb: int = 5_000


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    value: float | int | None
    threshold: float | int
    detail: str


def _scalar(engine: Engine, sql: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar()


def collect(engine: Engine, t: Thresholds | None = None) -> list[Check]:
    t = t or Thresholds()
    checks: list[Check] = []
    due = int(
        _scalar(engine, "SELECT count(*) FROM jobs WHERE status = 'queued' AND run_after <= now()")
        or 0
    )
    oldest = _scalar(
        engine,
        "SELECT extract(epoch FROM now() - min(run_after)) FROM jobs "
        "WHERE status = 'queued' AND run_after <= now()",
    )
    oldest_s = int(oldest) if oldest is not None else 0
    checks.append(
        Check(
            "queue_backlog",
            due < t.backlog_count,
            due,
            t.backlog_count,
            "due jobs waiting for a worker",
        )
    )
    checks.append(
        Check(
            "queue_oldest_wait_s",
            oldest_s < t.backlog_age_s,
            oldest_s,
            t.backlog_age_s,
            "age of the oldest due job; grows when no worker runs",
        )
    )
    with engine.connect() as conn:
        stale = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM jobs WHERE status = 'running' "
                    "AND locked_at < now() - make_interval(secs => :s)"
                ),
                {"s": t.stale_running_s},
            ).scalar()
            or 0
        )
    checks.append(
        Check(
            "stale_running_jobs",
            stale == 0,
            stale,
            0,
            "jobs locked longer than the stale limit (worker crash; reaped later)",
        )
    )
    dead = int(
        _scalar(
            engine,
            "SELECT count(*) FROM jobs WHERE status = 'dead' AND "
            "updated_at > now() - interval '1 hour'",
        )
        or 0
    )
    checks.append(
        Check(
            "dead_jobs_last_hour",
            dead < t.dead_per_hour,
            dead,
            t.dead_per_hour,
            "jobs that used all retries (see docs/OPERATIONS.md)",
        )
    )
    unknown = int(_scalar(engine, "SELECT count(*) FROM actions WHERE status = 'unknown'") or 0)
    checks.append(
        Check(
            "unknown_outcome_writes",
            unknown < t.unknown_actions,
            unknown,
            t.unknown_actions,
            "JSM writes that may or may not have happened",
        )
    )
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT count(*), count(*) FILTER (WHERE status <> 'ok') FROM llm_calls "
                "WHERE at > now() - interval '15 minutes'"
            )
        ).one()
    calls, failed = int(row[0]), int(row[1])
    rate = round(failed / calls, 4) if calls else 0.0
    llm_ok = calls < t.llm_min_calls or rate < t.llm_error_rate
    checks.append(
        Check(
            "llm_error_rate_15m",
            llm_ok,
            rate,
            t.llm_error_rate,
            f"{failed}/{calls} gateway calls failed or were invalid",
        )
    )
    with engine.connect() as conn:
        r = conn.execute(
            text(
                "SELECT count(*) FILTER (WHERE started_at > now() - interval '1 hour'),"
                " count(*) FILTER (WHERE started_at > now() - interval '1 hour' AND mode = 'auto'),"
                " count(*), count(*) FILTER (WHERE mode = 'auto') "
                "FROM agent_runs WHERE source = 'live' AND started_at > now() - interval '7 days'"
            )
        ).one()
    hour_n, hour_auto, week_n, week_auto = (int(x or 0) for x in r)
    hour_share = hour_auto / hour_n if hour_n else 0.0
    week_share = week_auto / week_n if week_n else 0.0
    spike = hour_n >= t.auto_min_runs and hour_share > max(week_share * t.auto_spike_ratio, 0.05)
    checks.append(
        Check(
            "auto_reply_spike",
            not spike,
            round(hour_share, 4),
            t.auto_spike_ratio,
            f"last hour {hour_auto}/{hour_n} auto vs 7-day share "
            f"{week_share:.2%}; kill switch: AUTO_REPLY_ENABLED=false",
        )
    )
    size_mb = int((_scalar(engine, "SELECT pg_database_size(current_database())") or 0) / 2**20)
    checks.append(
        Check(
            "database_size_mb",
            size_mb < t.db_size_mb,
            size_mb,
            t.db_size_mb,
            "Postgres database size",
        )
    )
    return checks


def status(engine: Engine, t: Thresholds | None = None) -> dict[str, Any]:
    checks = collect(engine, t)
    return {
        "ok": all(c.ok for c in checks),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "thresholds_are": "assumption (operational defaults; tune per deployment)",
        "checks": [asdict(c) for c in checks],
    }


def alert_failures(engine: Engine, alerter: Any, checks: list[Check]) -> int:
    """One Slack alert per failing check per hour (Alerter dedupes on the key)."""
    hour = int(time.time() // 3600)
    posted = 0
    for c in checks:
        if c.ok:
            continue
        text_ = (
            f":warning: CredDesk ops check *{c.name}* failed: value {c.value} "
            f"(limit {c.threshold}). {c.detail}"
        )
        if alerter.alert_once(f"ops:{c.name}:{hour}", text_):
            posted += 1
    return posted


def schedule_next(engine: Engine, interval_s: int) -> int:
    slot = int(time.time() // interval_s) + 1
    return enqueue(engine, JOB_KIND, {"slot": slot}, f"{JOB_KIND}:{slot}", delay_s=interval_s)


def _deps() -> tuple[Engine, Any, int]:
    from app.core.alerts import Alerter
    from app.core.settings import get_settings
    from app.db.session import get_engine
    from app.integrations.slack.client import build_slack_client

    settings = get_settings()
    engine = get_engine(settings.database_url)
    alerter = Alerter(build_slack_client(settings.slack_webhook_url.get_secret_value()), engine)
    return engine, alerter, settings.ops_monitor_interval_s


@register(JOB_KIND)
def handle_ops_monitor(job: Job) -> None:
    engine, alerter, interval = _deps()
    try:
        checks = collect(engine)
        failed = [c.name for c in checks if not c.ok]
        log.info("ops monitor", extra={"failed": failed})
        alert_failures(engine, alerter, checks)
    finally:
        schedule_next(engine, interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CredDesk operational checks")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--once", action="store_true", help="print the checks now")
    group.add_argument("--schedule", action="store_true", help="enqueue the first worker job")
    args = parser.parse_args(argv)
    from app.core.logging import configure_logging

    configure_logging()
    engine, _alerter, _interval = _deps()
    if args.schedule:
        job_id = enqueue(
            engine,
            JOB_KIND,
            {"slot": "bootstrap"},
            f"{JOB_KIND}:bootstrap:{time.strftime('%Y%m%d%H%M', time.gmtime())}",
        )
        print(f"scheduled ops_monitor job {job_id}")
        return 0
    report = status(engine)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
