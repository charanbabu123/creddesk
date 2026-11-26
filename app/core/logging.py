"""JSON logging with `ticket_key` and `trace_id` from contextvars, plus gateway/secret scrubbing.

Never log raw ticket bodies (CLAUDE.md rule 3). The `GatewayScrubFilter` sits on the root handler,
so records from every logger (uvicorn, sqlalchemy, openai) pass through it.
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from app.core.scrub import Scrubber, get_scrubber

ticket_key_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ticket_key", default=None
)
trace_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
_extra_var: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "log_extra", default=None
)

# Attributes every LogRecord has; anything else passed via `extra=` is emitted as a field.
_STANDARD_ATTRS = frozenset(
    vars(logging.LogRecord("x", logging.INFO, "x", 0, "x", None, None)).keys()
) | {"message", "asctime", "taskName"}


@contextmanager
def log_context(
    *, ticket_key: str | None = None, trace_id: str | None = None, **extra: Any
) -> Iterator[None]:
    """Attach `ticket_key`, `trace_id` and extra fields to every log line inside the block."""
    tokens: list[tuple[contextvars.ContextVar[Any], contextvars.Token[Any]]] = []
    if ticket_key is not None:
        tokens.append((ticket_key_var, ticket_key_var.set(ticket_key)))
    if trace_id is not None:
        tokens.append((trace_id_var, trace_id_var.set(trace_id)))
    if extra:
        merged = {**(_extra_var.get() or {}), **extra}
        tokens.append((_extra_var, _extra_var.set(merged)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


class GatewayScrubFilter(logging.Filter):
    """Replaces gateway host, base URL and secrets in message, args, exception text and extras."""

    def __init__(self, scrubber: Scrubber | None = None) -> None:
        super().__init__()
        self._scrubber = scrubber

    @property
    def scrubber(self) -> Scrubber:
        return self._scrubber or get_scrubber()

    def filter(self, record: logging.LogRecord) -> bool:
        scrubber = self.scrubber
        if not scrubber.active:
            return True
        try:
            message = record.getMessage()
        except Exception:  # a bad format string must not drop the record
            message = str(record.msg)
        record.msg = scrubber.scrub(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = scrubber.scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = scrubber.scrub(record.stack_info)
        for key, value in list(vars(record).items()):
            if key not in _STANDARD_ATTRS and isinstance(value, str | dict | list | tuple):
                setattr(record, key, scrubber.scrub_obj(value))
        return True


class JsonFormatter(logging.Formatter):
    def __init__(self, scrubber: Scrubber | None = None) -> None:
        super().__init__()
        self._scrubber = scrubber

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "ticket_key": ticket_key_var.get(),
            "trace_id": trace_id_var.get(),
        }
        payload.update(_extra_var.get() or {})
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and key not in payload:
                payload[key] = value
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            payload["exc"] = record.exc_text
        line = json.dumps(payload, default=str, ensure_ascii=False)
        # Belt and braces: scrub the final line too, in case a handler skipped the filter.
        scrubber = self._scrubber or get_scrubber()
        return scrubber.scrub(line) if scrubber.active else line


_configured_handler: logging.Handler | None = None


def configure_logging(level: str = "INFO", scrubber: Scrubber | None = None) -> None:
    """Install one JSON handler on the root logger (idempotent)."""
    global _configured_handler
    root = logging.getLogger()
    if _configured_handler is not None:
        root.removeHandler(_configured_handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter(scrubber))
    handler.addFilter(GatewayScrubFilter(scrubber))
    root.addHandler(handler)
    root.setLevel(level)
    _configured_handler = handler
    for noisy in ("httpx", "httpx2", "httpcore", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
