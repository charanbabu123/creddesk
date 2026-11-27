"""Tracer interface (SPEC §22): one trace per run, spans per node, tool call, LLM call, guardrail
check and side effect. Attributes pass through a masking hook before they are stored or exported."""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, runtime_checkable

from app.core.scrub import get_scrubber
from app.integrations.llm.records import LLMCallRecord

log = logging.getLogger(__name__)

RunSource = Literal["live", "demo", "replay", "eval"]
SpanKind = Literal["node", "tool", "llm", "guardrail", "side_effect", "other"]
Mask = Callable[[Any], Any]


def default_mask(value: Any) -> Any:
    """Span masking hook (SPEC §22), applied before spans reach Postgres or Langfuse: redact
    SSNs, DOBs, MRNs and patient details in every string, then scrub the gateway host and
    secrets. Every tracer gets this by default, not only the agent's."""
    from app.guardrails.redaction import redact_text

    def _walk(item: Any) -> Any:
        if isinstance(item, str):
            return redact_text(item)
        if isinstance(item, dict):
            return {k: _walk(v) for k, v in item.items()}
        if isinstance(item, list | tuple):
            return [_walk(v) for v in item]
        return item

    return get_scrubber().scrub_obj(_walk(value))


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class SpanRecord:
    id: uuid.UUID
    run_id: uuid.UUID
    name: str
    kind: SpanKind
    started_at: datetime
    parent_id: uuid.UUID | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    ended_at: datetime | None = None
    status: Literal["ok", "error"] = "ok"


@dataclass
class RunHandle:
    id: uuid.UUID
    trace_id: str
    source: RunSource
    started_at: datetime
    ticket_key: str | None = None
    graph_version: str | None = None
    spans: list[SpanRecord] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    mode: str | None = None
    outcome: str | None = None
    finished_at: datetime | None = None


@runtime_checkable
class RunExporter(Protocol):
    def export(self, run: RunHandle) -> bool: ...


@runtime_checkable
class Tracer(Protocol):
    def start_run(
        self,
        source: RunSource,
        *,
        ticket_key: str | None = None,
        graph_version: str | None = None,
        trace_id: str | None = None,
    ) -> RunHandle: ...

    def span(
        self,
        run: RunHandle,
        name: str,
        kind: SpanKind,
        attributes: dict[str, Any] | None = None,
        parent_id: uuid.UUID | None = None,
    ) -> AbstractContextManager[SpanRecord]: ...

    def record_llm_call(self, run: RunHandle, rec: LLMCallRecord) -> None: ...

    def finish_run(
        self, run: RunHandle, *, mode: str | None = None, outcome: str | None = None
    ) -> None: ...


def llm_span(run: RunHandle, rec: LLMCallRecord) -> SpanRecord:
    """An LLM-call span built by hand from `LLMClient` data (never a drop-in SDK wrapper)."""
    return SpanRecord(
        id=uuid.uuid4(),
        run_id=run.id,
        name=f"llm:{rec.role}",
        kind="llm",
        started_at=rec.at - timedelta(milliseconds=rec.latency_ms),
        ended_at=rec.at,
        status="ok" if rec.status == "ok" else "error",
        attributes={
            "provider": rec.provider,
            "model": rec.model,
            "resolved_model": rec.resolved_model,
            "prompt_version": rec.prompt_version,
            "structured_mode": rec.structured_mode,
            "tool_mode": rec.tool_mode,
            "tokens_in": rec.tokens_in,
            "tokens_out": rec.tokens_out,
            "latency_ms": rec.latency_ms,
            "upstream_latency_ms": rec.upstream_latency_ms,
            "retries": rec.retries,
            "status": rec.status,
            "error_kind": rec.error_kind,
        },
    )


class InMemoryTracer:
    """Keeps runs in memory; subclasses persist through the `_on_*` hooks."""

    def __init__(self, exporter: RunExporter | None = None, mask: Mask = default_mask) -> None:
        self.exporter = exporter
        self.mask = mask
        self.runs: list[RunHandle] = []
        self._lock = threading.Lock()

    def start_run(
        self,
        source: RunSource,
        *,
        ticket_key: str | None = None,
        graph_version: str | None = None,
        trace_id: str | None = None,
    ) -> RunHandle:
        run = RunHandle(
            id=uuid.uuid4(),
            trace_id=trace_id or uuid.uuid4().hex,
            source=source,
            started_at=_now(),
            ticket_key=ticket_key,
            graph_version=graph_version,
        )
        with self._lock:
            self.runs.append(run)
        self._safe(self._on_start, run)
        return run

    @contextmanager
    def span(
        self,
        run: RunHandle,
        name: str,
        kind: SpanKind,
        attributes: dict[str, Any] | None = None,
        parent_id: uuid.UUID | None = None,
    ) -> Iterator[SpanRecord]:
        record = SpanRecord(
            id=uuid.uuid4(),
            run_id=run.id,
            name=name,
            kind=kind,
            started_at=_now(),
            parent_id=parent_id,
            attributes=dict(attributes or {}),
        )
        try:
            yield record
        except BaseException:
            record.status = "error"
            raise
        finally:
            record.ended_at = _now()
            self._add_span(run, record)

    def record_llm_call(self, run: RunHandle, rec: LLMCallRecord) -> None:
        run.tokens_in += rec.tokens_in
        run.tokens_out += rec.tokens_out
        self._add_span(run, llm_span(run, rec))

    def finish_run(
        self, run: RunHandle, *, mode: str | None = None, outcome: str | None = None
    ) -> None:
        run.finished_at = _now()
        run.mode = mode
        run.outcome = outcome
        self._safe(self._on_finish, run)
        if self.exporter is not None:
            try:
                self.exporter.export(run)
            except Exception:
                log.exception("trace export failed", extra={"run_id": str(run.id)})

    def _add_span(self, run: RunHandle, record: SpanRecord) -> None:
        record.attributes = self.mask(record.attributes)
        with self._lock:
            run.spans.append(record)
        self._safe(self._on_span, run, record)

    def _safe(self, fn: Callable[..., None], *args: Any) -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("tracer persistence failed")

    def _on_start(self, run: RunHandle) -> None:
        return None

    def _on_span(self, run: RunHandle, span: SpanRecord) -> None:
        return None

    def _on_finish(self, run: RunHandle) -> None:
        return None
