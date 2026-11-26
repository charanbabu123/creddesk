"""In-memory tracer for tests."""

from __future__ import annotations

from app.tracing.base import InMemoryTracer, RunHandle, SpanRecord


class FakeTracer(InMemoryTracer):
    def spans_named(self, run: RunHandle, name: str) -> list[SpanRecord]:
        return [span for span in run.spans if span.name == name]
