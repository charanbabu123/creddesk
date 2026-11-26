"""Postgres job queue and worker: exactly-once under concurrency, idempotency, retries, dead letter,
stale-lock reaping."""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest
from sqlalchemy import Engine, select, text

from app.db.models import Job as JobRow
from app.db.models import MetricEvent
from app.db.session import make_engine
from app.queue.queue import Job, claim, complete, enqueue, reap_stale
from app.queue.worker import Worker


def rows(engine: Engine) -> list[JobRow]:
    from sqlalchemy.orm import Session

    with Session(engine) as session:
        return list(session.scalars(select(JobRow).order_by(JobRow.id)))


def test_fifty_jobs_two_workers_each_job_runs_exactly_once(engine: Engine, db_url: str) -> None:
    for i in range(50):
        enqueue(engine, "count", {"i": i}, f"count:{i}")
    seen: list[int] = []
    per_worker: dict[str, int] = {}
    lock = threading.Lock()

    def handler_for(name: str):  # type: ignore[no-untyped-def]
        def handler(job: Job) -> None:
            time.sleep(0.005)
            with lock:
                seen.append(job.payload["i"])
                per_worker[name] = per_worker.get(name, 0) + 1

        return handler

    engines = [make_engine(db_url), make_engine(db_url)]
    workers = [
        Worker(e, {"count": handler_for(f"w{n}")}, worker_id=f"w{n}", reap_every_s=3600)
        for n, e in enumerate(engines)
    ]
    threads = [threading.Thread(target=w.drain) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    for e in engines:
        e.dispose()

    assert sorted(seen) == list(range(50))  # every job, none twice
    assert sum(per_worker.values()) == 50
    jobs = rows(engine)
    assert {j.status for j in jobs} == {"done"}
    assert {j.attempts for j in jobs} == {1}
    assert all(j.finished_at is not None for j in jobs)


def test_duplicate_enqueue_returns_the_same_job(engine: Engine) -> None:
    first = enqueue(engine, "k", {"a": 1}, "ticket:CD-1:triage:evt-1")
    second = enqueue(engine, "k", {"a": 2}, "ticket:CD-1:triage:evt-1")
    assert first == second
    [job] = rows(engine)
    assert job.payload == {"a": 1}


def test_retry_then_success(engine: Engine) -> None:
    calls: list[int] = []

    def flaky(job: Job) -> None:
        calls.append(job.attempts)
        if len(calls) == 1:
            raise RuntimeError("transient")

    enqueue(engine, "flaky", {}, "flaky:1")
    worker = Worker(engine, {"flaky": flaky}, worker_id="w", backoff=lambda attempt: 0.0)
    worker.drain()
    [job] = rows(engine)
    assert calls == [1, 2]
    assert (job.status, job.attempts) == ("done", 2)
    assert job.last_error == "RuntimeError: transient"


def test_backoff_delays_the_next_attempt(engine: Engine) -> None:
    enqueue(engine, "fail", {}, "fail:delay")
    worker = Worker(engine, {"fail": _boom}, worker_id="w", backoff=lambda attempt: 3600.0)
    assert worker.drain() == 1  # second attempt is not due yet
    [job] = rows(engine)
    assert (job.status, job.attempts) == ("queued", 1)


def _boom(job: Job) -> None:
    raise ValueError("always fails")


def test_dead_letter_after_five_attempts(engine: Engine) -> None:
    enqueue(engine, "fail", {}, "fail:1")
    worker = Worker(engine, {"fail": _boom}, worker_id="w", backoff=lambda attempt: 0.0)
    assert worker.drain() == 5
    [job] = rows(engine)
    assert (job.status, job.attempts) == ("dead", 5)
    assert job.last_error == "ValueError: always fails"
    from sqlalchemy.orm import Session

    with Session(engine) as session:
        events = list(session.scalars(select(MetricEvent)))
    assert [e.name for e in events] == ["queue.dead_letter"]
    assert events[0].labels["kind"] == "fail"


def test_unknown_kinds_fail_and_errors_are_scrubbed(engine: Engine, test_scrubber: object) -> None:
    from tests.conftest import FAKE_GATEWAY_HOST

    def leaky(job: Job) -> None:
        raise ConnectionError(f"cannot reach {FAKE_GATEWAY_HOST}")

    enqueue(engine, "leaky", {}, "leaky:1")
    enqueue(engine, "nobody-handles-this", {}, "unknown:1")
    Worker(engine, {"leaky": leaky}, worker_id="w", backoff=lambda a: 3600).drain()
    errors = {j.kind: j.last_error or "" for j in rows(engine)}
    assert FAKE_GATEWAY_HOST not in errors["leaky"]
    assert "[gateway]" in errors["leaky"]
    assert "no handler registered" in errors["nobody-handles-this"]


def test_stale_locks_are_reaped_and_the_job_runs_again(engine: Engine) -> None:
    enqueue(engine, "slow", {}, "slow:1")
    crashed = claim(engine, "crashed-worker")
    assert crashed is not None
    with engine.begin() as conn:
        conn.execute(text("UPDATE jobs SET locked_at = now() - interval '20 minutes'"))
    assert reap_stale(engine, timedelta(minutes=10)) == 1

    ran: list[int] = []
    Worker(engine, {"slow": lambda job: ran.append(job.attempts)}, worker_id="w").drain()
    assert ran == [2]
    assert not complete(engine, crashed, "crashed-worker")  # the late finisher can't overwrite
    [job] = rows(engine)
    assert job.status == "done"


def test_reaping_dead_letters_jobs_out_of_attempts(engine: Engine) -> None:
    enqueue(engine, "slow", {}, "slow:2", max_attempts=1)
    assert claim(engine, "crashed") is not None
    with engine.begin() as conn:
        conn.execute(text("UPDATE jobs SET locked_at = now() - interval '1 hour'"))
    reap_stale(engine, timedelta(minutes=10))
    [job] = rows(engine)
    assert job.status == "dead"


def test_delayed_jobs_wait_for_run_after(engine: Engine) -> None:
    enqueue(engine, "later", {}, "later:1", delay_s=3600)
    assert claim(engine, "w") is None


@pytest.mark.parametrize("bad_key", ["", "   ", None])
def test_idempotency_key_is_required(engine: Engine, bad_key: str | None) -> None:
    with pytest.raises(ValueError, match="idempotency key"):
        enqueue(engine, "k", {}, bad_key)  # type: ignore[arg-type]
    assert rows(engine) == []
