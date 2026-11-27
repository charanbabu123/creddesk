"""Ops checks trip on the conditions they describe, and alert once per check per hour."""

from __future__ import annotations

from sqlalchemy import Engine, text

from app.core.alerts import Alerter
from app.integrations.slack.client import FakeSlackClient
from app.ops.monitor import Thresholds, alert_failures, collect, status


def _by_name(engine: Engine, t: Thresholds | None = None) -> dict[str, bool]:
    return {c.name: c.ok for c in collect(engine, t)}


def test_all_clear_on_an_empty_database(engine: Engine) -> None:
    assert status(engine)["ok"] is True


def test_each_failure_condition_trips_its_check(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO jobs (kind, idempotency_key, status, run_after) VALUES "
            "('jsm_event', 'old', 'queued', now() - interval '2 hours'),"
            "('jsm_event', 'dead', 'dead', now())"
        ))  # fmt: skip
        conn.execute(text(
            "INSERT INTO jobs (kind, idempotency_key, status, locked_at) "
            "VALUES ('jsm_event', 'stuck', 'running', now() - interval '1 hour')"
        ))  # fmt: skip
        conn.execute(text(
            "INSERT INTO actions (idempotency_key, kind, status) "
            "VALUES ('CRED-1:comment:x', 'comment_public', 'unknown')"
        ))  # fmt: skip
    got = _by_name(engine, Thresholds(backlog_count=1))
    assert got["queue_backlog"] is False
    assert got["queue_oldest_wait_s"] is False
    assert got["stale_running_jobs"] is False
    assert got["dead_jobs_last_hour"] is False
    assert got["unknown_outcome_writes"] is False
    assert got["llm_error_rate_15m"] is True  # no calls: not enough data to fail
    slack = FakeSlackClient()
    alerter = Alerter(slack, engine)
    checks = collect(engine)
    first = alert_failures(engine, alerter, checks)
    second = alert_failures(engine, alerter, checks)
    assert first >= 4
    assert second == 0  # deduplicated within the hour


def test_auto_reply_spike(engine: Engine) -> None:
    with engine.begin() as conn:
        # a week of mostly drafts, then an hour of nearly all auto replies
        conn.execute(text(
            "INSERT INTO agent_runs (id, trace_id, source, mode, started_at) "
            "SELECT gen_random_uuid(), 't', 'live', 'draft', now() - interval '3 days' "
            "FROM generate_series(1, 90)"
        ))  # fmt: skip
        conn.execute(text(
            "INSERT INTO agent_runs (id, trace_id, source, mode, started_at) "
            "SELECT gen_random_uuid(), 't', 'live', 'auto', now() - interval '10 minutes' "
            "FROM generate_series(1, 12)"
        ))  # fmt: skip
    assert _by_name(engine)["auto_reply_spike"] is False
