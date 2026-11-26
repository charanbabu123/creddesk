"""Langfuse export for live and demo runs only (SPEC §22, ADR-004), hand-built over httpx.

Langfuse Cloud sunset the legacy batch ingestion API on 2026-11-16, so runs go out as
OTLP/HTTP JSON:
- Endpoint `POST {LANGFUSE_HOST}/api/public/otel/v1/traces`, Basic auth (public:secret), header
  `x-langfuse-ingestion-version: 4`.
- Attributes: `langfuse.observation.type`, `langfuse.trace.name`, `langfuse.trace.metadata.*`,
  `langfuse.observation.metadata.*`, `gen_ai.request.model`, `gen_ai.usage.*`.
https://langfuse.com/integrations/native/opentelemetry
https://langfuse.com/faq/all/deprecated-api-migration
Billable units = traces + observations + scores, 1 unit each:
https://langfuse.com/docs/administration/billable-units

Export happens only when the run's source is live or demo, keys are set, and this month's
exported units plus this run's units stay within LANGFUSE_MONTHLY_UNIT_CAP. Failures are logged,
never raised.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import httpx
from sqlalchemy import Engine

from app.metrics.events import emit_metric, sum_metric
from app.tracing.base import Mask, RunHandle, SpanRecord, default_mask

log = logging.getLogger(__name__)

EXPORT_SOURCES = frozenset({"live", "demo"})
UNITS_METRIC = "langfuse.units"
OTLP_PATH = "/api/public/otel/v1/traces"
_OBSERVATION_TYPES = {"llm": "generation", "tool": "tool", "guardrail": "guardrail"}


def month_start(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@runtime_checkable
class UnitCounter(Protocol):
    def used_this_month(self, now: datetime) -> int: ...

    def add(self, units: int, now: datetime) -> None: ...


class InMemoryUnitCounter:
    def __init__(self, used: int = 0) -> None:
        self.used = used
        self._lock = threading.Lock()

    def used_this_month(self, now: datetime) -> int:
        return self.used

    def add(self, units: int, now: datetime) -> None:
        with self._lock:
            self.used += units


class PgUnitCounter:
    """Exported units live in `metric_events` (`langfuse.units`), summed per UTC month."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def used_this_month(self, now: datetime) -> int:
        return int(sum_metric(self.engine, UNITS_METRIC, since=month_start(now)))

    def add(self, units: int, now: datetime) -> None:
        emit_metric(self.engine, UNITS_METRIC, float(units))


def run_units(run: RunHandle) -> int:
    """Trace + root observation + one observation per span (conservative)."""
    return 2 + len(run.spans)


def _nanos(ts: datetime) -> str:
    return str(int(ts.timestamp() * 1_000_000_000))


def _span_id(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()[:16]


def _attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, str):
        return {"key": key, "value": {"stringValue": value}}
    return {"key": key, "value": {"stringValue": json.dumps(value, default=str)}}


def _attrs(pairs: dict[str, Any]) -> list[dict[str, Any]]:
    return [_attr(k, v) for k, v in pairs.items() if v is not None]


def build_otlp_payload(run: RunHandle, mask: Mask = default_mask) -> dict[str, Any]:
    trace_id = run.id.hex
    root_id = _span_id(run.id.bytes)
    finished = run.finished_at or datetime.now(UTC)
    root_attrs: dict[str, Any] = {
        "langfuse.trace.name": f"creddesk.run.{run.source}",
        "langfuse.observation.type": "span",
        "langfuse.trace.metadata.source": run.source,
        "langfuse.trace.metadata.ticket_key": run.ticket_key,
        "langfuse.trace.metadata.trace_id": run.trace_id,
        "langfuse.trace.metadata.graph_version": run.graph_version,
        "langfuse.trace.metadata.mode": run.mode,
        "langfuse.trace.metadata.outcome": run.outcome,
    }
    spans: list[dict[str, Any]] = [
        {
            "traceId": trace_id,
            "spanId": root_id,
            "name": "run",
            "kind": 1,
            "startTimeUnixNano": _nanos(run.started_at),
            "endTimeUnixNano": _nanos(finished),
            "attributes": _attrs(mask(root_attrs)),
            "status": {"code": 1},
        }
    ]
    for span in run.spans:
        spans.append(_otlp_span(trace_id, root_id, span, mask))
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attrs({"service.name": "creddesk"})},
                "scopeSpans": [
                    {"scope": {"name": "creddesk.tracing", "version": "1"}, "spans": spans}
                ],
            }
        ]
    }


def _otlp_span(trace_id: str, root_id: str, span: SpanRecord, mask: Mask) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "langfuse.observation.type": _OBSERVATION_TYPES.get(span.kind, "span"),
        "langfuse.observation.metadata.kind": span.kind,
    }
    attributes = dict(span.attributes)
    if span.kind == "llm":
        attrs["gen_ai.request.model"] = attributes.get("model")
        attrs["gen_ai.usage.input_tokens"] = attributes.get("tokens_in")
        attrs["gen_ai.usage.output_tokens"] = attributes.get("tokens_out")
    for key, value in attributes.items():
        attrs[f"langfuse.observation.metadata.{key}"] = value
    ended = span.ended_at or span.started_at
    return {
        "traceId": trace_id,
        "spanId": _span_id(span.id.bytes),
        "parentSpanId": _span_id(span.parent_id.bytes) if span.parent_id else root_id,
        "name": span.name,
        "kind": 1,
        "startTimeUnixNano": _nanos(span.started_at),
        "endTimeUnixNano": _nanos(ended),
        "attributes": _attrs(mask(attrs)),
        "status": {"code": 1 if span.status == "ok" else 2},
    }


class LangfuseExporter:
    def __init__(
        self,
        *,
        host: str,
        public_key: str,
        secret_key: str,
        monthly_unit_cap: int,
        counter: UnitCounter,
        http: httpx.Client | None = None,
        mask: Mask = default_mask,
        timeout_s: float = 10.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        on_skip: Callable[[str, RunHandle], None] | None = None,
    ) -> None:
        self.host = host.rstrip("/")
        self._auth = (public_key, secret_key)
        self.monthly_unit_cap = monthly_unit_cap
        self.counter = counter
        self._http = http
        self._timeout_s = timeout_s
        self.mask = mask
        self._clock = clock
        self._on_skip = on_skip

    @property
    def enabled(self) -> bool:
        return bool(self.host and self._auth[0] and self._auth[1])

    def export(self, run: RunHandle) -> bool:
        if run.source not in EXPORT_SOURCES:
            return False  # eval and replay traces stay in Postgres
        if not self.enabled:
            return False
        now = self._clock()
        units = run_units(run)
        used = self.counter.used_this_month(now)
        if used + units > self.monthly_unit_cap:
            log.warning(
                "langfuse monthly unit cap reached; export skipped",
                extra={"used": used, "units": units, "cap": self.monthly_unit_cap},
            )
            if self._on_skip is not None:
                self._on_skip("cap", run)
            return False
        payload = build_otlp_payload(run, self.mask)
        try:
            response = self._post(payload)
        except httpx.HTTPError as exc:
            log.warning("langfuse export failed", extra={"error": type(exc).__name__})
            return False
        if response.status_code >= 300:
            log.warning("langfuse export rejected", extra={"status": response.status_code})
            return False
        self.counter.add(units, now)
        return True

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        kwargs: dict[str, Any] = {
            "json": payload,
            "auth": self._auth,
            "headers": {"x-langfuse-ingestion-version": "4"},
        }
        url = f"{self.host}{OTLP_PATH}"
        if self._http is not None:
            return self._http.post(url, **kwargs)
        with httpx.Client(timeout=self._timeout_s) as http:
            return http.post(url, **kwargs)
