"""Idempotent side effects over the `actions` table (CLAUDE.md rule 10).

`run_once` performs a side effect at most once per idempotency key, even across job retries and
concurrent workers: the row is locked while the effect runs, and a `done` row short-circuits.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models import Action


def action_key(ticket_key: str, action: str, source_event_id: str) -> str:
    """Idempotency key = ticket key + action + source event id."""
    return f"{ticket_key}:{action}:{source_event_id}"


@dataclass(frozen=True)
class ActionResult:
    idempotency_key: str
    executed: bool
    response_ref: str | None


def run_once(
    engine: Engine,
    idempotency_key: str,
    kind: str,
    ticket_key: str | None,
    fn: Callable[[], str | None],
    *,
    dry_run: bool = False,
) -> ActionResult:
    """Run `fn` unless this key already succeeded. `fn` returns a reference (e.g. a comment id)."""
    with engine.begin() as conn:
        conn.execute(
            pg_insert(Action)
            .values(
                idempotency_key=idempotency_key,
                ticket_key=ticket_key,
                kind=kind,
                status="pending",
                dry_run=dry_run,
            )
            .on_conflict_do_nothing(index_elements=[Action.idempotency_key])
        )
        row = conn.execute(
            select(Action.status, Action.response_ref)
            .where(Action.idempotency_key == idempotency_key)
            .with_for_update()
        ).one()
        if row.status == "done":
            return ActionResult(idempotency_key, executed=False, response_ref=row.response_ref)
        error: Exception | None = None
        ref: str | None = None
        try:
            ref = fn()
        except Exception as exc:
            error = exc
        conn.execute(
            update(Action)
            .where(Action.idempotency_key == idempotency_key)
            .values(
                status="failed" if error else "done",
                response_ref=None if error else ref,
                dry_run=dry_run,
            )
        )
    if error is not None:
        raise error
    return ActionResult(idempotency_key, executed=True, response_ref=ref)
