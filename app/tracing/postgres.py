"""Postgres tracer: writes `agent_runs` and `run_spans` for every run, whatever its source."""

from __future__ import annotations

from sqlalchemy import Engine, insert, update

from app.db.models import AgentRun, RunSpan
from app.tracing.base import InMemoryTracer, Mask, RunExporter, RunHandle, SpanRecord, default_mask


class PostgresTracer(InMemoryTracer):
    def __init__(
        self, engine: Engine, exporter: RunExporter | None = None, mask: Mask = default_mask
    ) -> None:
        super().__init__(exporter=exporter, mask=mask)
        self.engine = engine

    def _on_start(self, run: RunHandle) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                insert(AgentRun).values(
                    id=run.id,
                    ticket_key=run.ticket_key,
                    trace_id=run.trace_id,
                    source=run.source,
                    graph_version=run.graph_version,
                    started_at=run.started_at,
                )
            )

    def _on_span(self, run: RunHandle, span: SpanRecord) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                insert(RunSpan).values(
                    id=span.id,
                    run_id=run.id,
                    parent_id=span.parent_id,
                    name=span.name,
                    kind=span.kind,
                    attributes_redacted=span.attributes,
                    started_at=span.started_at,
                    ended_at=span.ended_at,
                    status=span.status,
                )
            )

    def _on_finish(self, run: RunHandle) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(AgentRun)
                .where(AgentRun.id == run.id)
                .values(
                    finished_at=run.finished_at,
                    mode=run.mode,
                    outcome=run.outcome,
                    tokens_in=run.tokens_in,
                    tokens_out=run.tokens_out,
                )
            )
