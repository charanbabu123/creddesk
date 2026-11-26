"""Tracer: eval/replay never exported, live/demo exported, unit cap, no keys, masking, failures."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator

import httpx
import pytest
import respx

from app.core.prompts import load_prompt
from app.core.scrub import Scrubber
from app.integrations.llm.fake import reply
from app.tracing.base import RunHandle, RunSource
from app.tracing.fake import FakeTracer
from app.tracing.langfuse import (
    OTLP_PATH,
    InMemoryUnitCounter,
    LangfuseExporter,
    build_otlp_payload,
    run_units,
)
from tests.conftest import FAKE_GATEWAY_HOST
from tests.unit.llm_helpers import BIG_BUDGET, Answer, harness

HOST = "https://langfuse.example.test"
URL = HOST + OTLP_PATH


@pytest.fixture
def mocked() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.post(URL).mock(return_value=httpx.Response(200, json={}))
        yield router


def exporter(
    counter: InMemoryUnitCounter | None = None, *, cap: int = 45_000, keys: bool = True
) -> LangfuseExporter:
    return LangfuseExporter(
        host=HOST,
        public_key="pk-lf-test" if keys else "",
        secret_key="sk-lf-test" if keys else "",
        monthly_unit_cap=cap,
        counter=counter or InMemoryUnitCounter(),
        http=httpx.Client(),
    )


def finished_run(tracer: FakeTracer, source: RunSource) -> RunHandle:
    run = tracer.start_run(source, ticket_key="CD-1", graph_version="g1")
    with tracer.span(run, "triage", "node", {"intent": "status_check"}):
        pass
    tracer.finish_run(run, mode="draft", outcome="drafted")
    return run


@pytest.mark.parametrize("source", ["eval", "replay"])
def test_eval_and_replay_runs_are_never_exported(
    mocked: respx.MockRouter, source: RunSource
) -> None:
    counter = InMemoryUnitCounter()
    tracer = FakeTracer(exporter=exporter(counter))
    finished_run(tracer, source)
    assert mocked.calls.call_count == 0
    assert counter.used == 0


@pytest.mark.parametrize("source", ["live", "demo"])
def test_live_and_demo_runs_are_exported_as_otlp(
    mocked: respx.MockRouter, source: RunSource
) -> None:
    counter = InMemoryUnitCounter()
    tracer = FakeTracer(exporter=exporter(counter))
    run = finished_run(tracer, source)
    assert mocked.calls.call_count == 1
    request = mocked.calls.last.request
    assert request.headers["x-langfuse-ingestion-version"] == "4"
    expected_auth = base64.b64encode(b"pk-lf-test:sk-lf-test").decode()
    assert request.headers["authorization"] == f"Basic {expected_auth}"
    payload = json.loads(request.content)
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) == 1 + len(run.spans)
    assert {s["traceId"] for s in spans} == {run.id.hex}
    root_id = spans[0]["spanId"]
    assert all(s["parentSpanId"] == root_id for s in spans[1:])
    assert counter.used == run_units(run)


def test_no_keys_means_no_export(mocked: respx.MockRouter) -> None:
    tracer = FakeTracer(exporter=exporter(keys=False))
    finished_run(tracer, "live")
    assert mocked.calls.call_count == 0


def test_monthly_cap_stops_export(mocked: respx.MockRouter) -> None:
    counter = InMemoryUnitCounter(used=44_999)
    tracer = FakeTracer(exporter=exporter(counter, cap=45_000))
    finished_run(tracer, "live")
    assert mocked.calls.call_count == 0
    assert counter.used == 44_999


def test_export_failures_are_logged_not_raised() -> None:
    counter = InMemoryUnitCounter()
    with respx.mock() as router:
        router.post(URL).mock(return_value=httpx.Response(500))
        tracer = FakeTracer(exporter=exporter(counter))
        finished_run(tracer, "live")
    with respx.mock() as router:
        router.post(URL).mock(side_effect=httpx.ConnectError("down"))
        finished_run(tracer, "live")
    assert counter.used == 0


def test_masking_runs_before_storage_and_export() -> None:
    scrubber = Scrubber(hosts=[FAKE_GATEWAY_HOST])
    tracer = FakeTracer(mask=scrubber.scrub_obj)
    run = tracer.start_run("live")
    with tracer.span(run, "tool", "tool", {"url": f"https://{FAKE_GATEWAY_HOST}/v1"}):
        pass
    tracer.finish_run(run)
    assert run.spans[0].attributes["url"] == "https://[gateway]/v1"
    payload = json.dumps(build_otlp_payload(run, scrubber.scrub_obj))
    assert FAKE_GATEWAY_HOST not in payload


def test_llm_calls_become_generation_spans_with_usage() -> None:
    tracer = FakeTracer()
    h = harness([reply('{"city": "Paris", "population_millions": 2}', tokens_in=9, tokens_out=4)])
    h.client.tracer = tracer
    run = tracer.start_run("live", ticket_key="CD-9")
    h.client.structured(
        "reasoning", load_prompt("smoke.extract"), "hi", Answer, BIG_BUDGET, run=run
    )
    [span] = run.spans
    assert (span.kind, span.name) == ("llm", "llm:reasoning")
    assert span.attributes["tokens_in"] == 9
    assert span.attributes["structured_mode"] == "json_schema"
    assert (run.tokens_in, run.tokens_out) == (9, 4)
    assert h.recorder.records[0].run_id == run.id
    otlp = build_otlp_payload(run)
    attrs = {
        a["key"]: a["value"]
        for a in otlp["resourceSpans"][0]["scopeSpans"][0]["spans"][1]["attributes"]
    }
    assert attrs["langfuse.observation.type"] == {"stringValue": "generation"}
    assert attrs["gen_ai.usage.input_tokens"] == {"intValue": "9"}


def test_span_errors_are_marked() -> None:
    tracer = FakeTracer()
    run = tracer.start_run("eval")
    with pytest.raises(RuntimeError), tracer.span(run, "boom", "node"):
        raise RuntimeError("x")
    assert run.spans[0].status == "error"
