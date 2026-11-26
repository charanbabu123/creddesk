"""Metric events: one row per observation in `metric_events` (SPEC §6)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Engine, func, insert, select

from app.db.models import MetricEvent


def emit_metric(
    bind: Engine | Connection,
    name: str,
    value: float = 1.0,
    labels: dict[str, Any] | None = None,
) -> None:
    stmt = insert(MetricEvent).values(name=name, value=value, labels=labels or {})
    if isinstance(bind, Engine):
        with bind.begin() as conn:
            conn.execute(stmt)
    else:
        bind.execute(stmt)


def sum_metric(bind: Engine | Connection, name: str, since: datetime | None = None) -> float:
    stmt = select(func.coalesce(func.sum(MetricEvent.value), 0.0)).where(MetricEvent.name == name)
    if since is not None:
        stmt = stmt.where(MetricEvent.at >= since)
    if isinstance(bind, Engine):
        with bind.connect() as conn:
            return float(conn.execute(stmt).scalar_one())
    return float(bind.execute(stmt).scalar_one())
