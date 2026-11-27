"""Idempotent side effects over the `actions` table (CLAUDE.md rule 10).

`run_once` performs a side effect at most once per idempotency key, even across job retries and
concurrent workers: the row is locked while the effect runs, and a `done` row short-circuits.

Outcomes: `done` (applied), `failed` (definitely not applied: the service refused it, e.g. a 4xx,
so a retry may run it again) and `unknown` (the request may have been applied: a timeout, a dropped
connection or a 5xx after sending). An `unknown` action is never re-run blindly and never reported
as done: the next attempt first calls `reconcile`, which looks for the effect (e.g. CredDesk's
comment on the issue) and returns its reference, or None when it is certainly absent. Without a
reconcile function the action stays `unknown` and raises `OutcomeUnknown`, so a person checks it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, select, update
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
    reconciled: bool = False


class OutcomeUnknown(RuntimeError):
    """A previous attempt may have applied this side effect, and it can't be checked safely."""


def outcome_unknown(exc: BaseException) -> bool:
    """True when the failed call may still have taken effect (errors opt in via an attribute)."""
    return bool(getattr(exc, "outcome_unknown", False))


def run_once(
    engine: Engine,
    idempotency_key: str,
    kind: str,
    ticket_key: str | None,
    fn: Callable[[], str | None],
    *,
    dry_run: bool = False,
    reconcile: Callable[[], str | None] | None = None,
) -> ActionResult:
    """Run `fn` unless this key already succeeded. `fn` returns a reference (e.g. a comment id).

    `reconcile` (for effects that aren't naturally idempotent, like comments) finds an effect a
    previous attempt may have applied; idempotent effects (a PUT of the same field values) can
    pass `lambda: None` to allow a plain re-run after an unknown outcome.
    """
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
        if row.status == "unknown":
            if reconcile is None:
                raise OutcomeUnknown(f"{kind} for {ticket_key}: earlier outcome unknown")
            found = reconcile()  # an exception here leaves the row `unknown`
            if found is not None:
                _set(conn, idempotency_key, "done", found, dry_run)
                return ActionResult(idempotency_key, False, found, reconciled=True)
        error: Exception | None = None
        ref: str | None = None
        try:
            ref = fn()
        except Exception as exc:
            error = exc
        if error is None:
            _set(conn, idempotency_key, "done", ref, dry_run)
        else:
            status = "unknown" if outcome_unknown(error) else "failed"
            _set(conn, idempotency_key, status, None, dry_run)
    if error is not None:
        raise error
    return ActionResult(idempotency_key, executed=True, response_ref=ref)


def _set(conn: Connection, key: str, status: str, ref: str | None, dry_run: bool) -> None:
    conn.execute(
        update(Action)
        .where(Action.idempotency_key == key)
        .values(status=status, response_ref=ref, dry_run=dry_run)
    )
