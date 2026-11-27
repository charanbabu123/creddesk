"""Job handler registry: `@register("kind")` maps a job kind to a handler. Handlers live in
app/queue/handlers.py and app/analytics/sla_monitor.py; the worker imports both at start."""

from __future__ import annotations

from collections.abc import Callable

from app.queue.queue import Job

Handler = Callable[[Job], None]

HANDLERS: dict[str, Handler] = {}


def register(kind: str) -> Callable[[Handler], Handler]:
    def decorator(fn: Handler) -> Handler:
        if kind in HANDLERS and HANDLERS[kind] is not fn:
            raise ValueError(f"handler already registered for job kind {kind!r}")
        HANDLERS[kind] = fn
        return fn

    return decorator
