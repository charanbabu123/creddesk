"""Postgres job queue (SPEC §10): `FOR UPDATE SKIP LOCKED`, backoff, at most 5 attempts, then dead.

A job is claimed and committed before its handler runs, so a crash leaves it `running` with a lock
timestamp; `reap_stale` requeues it after the visibility timeout.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import Engine, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.backoff import full_jitter
from app.core.scrub import scrub
from app.db.models import Job as JobRow
from app.metrics.events import emit_metric

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
MAX_ERROR_CHARS = 2000


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    idempotency_key: str


def default_backoff(attempt: int) -> float:
    """Seconds before the next attempt after failed attempt number `attempt`."""
    return full_jitter(attempt, base_s=2.0, cap_s=300.0)


def enqueue(
    engine: Engine,
    kind: str,
    payload: dict[str, Any],
    idempotency_key: str,
    *,
    delay_s: float = 0.0,
    max_attempts: int = MAX_ATTEMPTS,
) -> int:
    """Insert a job unless its idempotency key exists; return the job id either way."""
    if not idempotency_key or not idempotency_key.strip():
        raise ValueError("every job needs a non-empty idempotency key")
    stmt = (
        pg_insert(JobRow)
        .values(
            kind=kind,
            payload=payload,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            run_after=text("now() + make_interval(secs => :delay_s)").bindparams(
                delay_s=float(delay_s)
            ),
        )
        .on_conflict_do_nothing(index_elements=[JobRow.idempotency_key])
        .returning(JobRow.id)
    )
    with engine.begin() as conn:
        job_id = conn.execute(stmt).scalar_one_or_none()
        if job_id is None:
            job_id = conn.execute(
                select(JobRow.id).where(JobRow.idempotency_key == idempotency_key)
            ).scalar_one()
    return int(job_id)


_CLAIM_SQL = text(
    """
    UPDATE jobs
       SET status = 'running', attempts = attempts + 1, locked_at = now(), locked_by = :worker,
           updated_at = now()
     WHERE id = (
            SELECT id FROM jobs
             WHERE status = 'queued' AND run_after <= now()
             ORDER BY run_after, id
             FOR UPDATE SKIP LOCKED
             LIMIT 1)
    RETURNING id, kind, payload, attempts, max_attempts, idempotency_key
    """
)


def claim(engine: Engine, worker_id: str) -> Job | None:
    """Lock the next due job for this worker and commit the claim before returning it."""
    with engine.begin() as conn:
        row = conn.execute(_CLAIM_SQL, {"worker": worker_id}).mappings().first()
    if row is None:
        return None
    return Job(
        id=int(row["id"]),
        kind=str(row["kind"]),
        payload=dict(row["payload"] or {}),
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        idempotency_key=str(row["idempotency_key"]),
    )


def complete(engine: Engine, job: Job, worker_id: str) -> bool:
    with engine.begin() as conn:
        result = conn.execute(
            text(
                "UPDATE jobs SET status = 'done', finished_at = now(), updated_at = now(), "
                "locked_at = NULL WHERE id = :id AND status = 'running' AND locked_by = :worker"
            ),
            {"id": job.id, "worker": worker_id},
        )
    return result.rowcount == 1


def fail(
    engine: Engine,
    job: Job,
    worker_id: str,
    error: str,
    *,
    backoff: Callable[[int], float] = default_backoff,
) -> str:
    """Record a failed attempt: requeue with backoff, or dead-letter after the last attempt.

    Returns the new status ("queued" or "dead"), or "lost" if the lock was reaped meanwhile.
    """
    message = scrub(error)[:MAX_ERROR_CHARS]
    dead = job.attempts >= job.max_attempts
    with engine.begin() as conn:
        if dead:
            result = conn.execute(
                text(
                    "UPDATE jobs SET status = 'dead', last_error = :err, finished_at = now(), "
                    "updated_at = now(), locked_at = NULL "
                    "WHERE id = :id AND status = 'running' AND locked_by = :worker"
                ),
                {"id": job.id, "worker": worker_id, "err": message},
            )
            if result.rowcount == 1:
                emit_metric(conn, "queue.dead_letter", 1.0, {"kind": job.kind, "job_id": job.id})
        else:
            delay = max(0.0, backoff(job.attempts))
            result = conn.execute(
                text(
                    "UPDATE jobs SET status = 'queued', last_error = :err, locked_at = NULL, "
                    "locked_by = NULL, updated_at = now(), "
                    "run_after = now() + make_interval(secs => :delay) "
                    "WHERE id = :id AND status = 'running' AND locked_by = :worker"
                ),
                {"id": job.id, "worker": worker_id, "err": message, "delay": delay},
            )
    if result.rowcount != 1:
        return "lost"
    if dead:
        log.error("job dead-lettered", extra={"job_id": job.id, "kind": job.kind})
    return "dead" if dead else "queued"


def reap_stale(engine: Engine, visibility_timeout: timedelta) -> int:
    """Requeue `running` jobs whose lock is older than the visibility timeout (crash recovery).

    Jobs that already used their last attempt are dead-lettered instead.
    """
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                """
                UPDATE jobs
                   SET status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'queued' END,
                       finished_at = CASE WHEN attempts >= max_attempts THEN now() END,
                       locked_at = NULL, locked_by = NULL, run_after = now(), updated_at = now(),
                       last_error = 'stale lock reaped'
                 WHERE status = 'running' AND locked_at < now() - make_interval(secs => :secs)
                RETURNING id, kind, status
                """
            ),
            {"secs": visibility_timeout.total_seconds()},
        ).all()
        for row in rows:
            if row.status == "dead":
                emit_metric(conn, "queue.dead_letter", 1.0, {"kind": row.kind, "job_id": row.id})
    if rows:
        log.warning("reaped stale jobs", extra={"count": len(rows)})
    return len(rows)
