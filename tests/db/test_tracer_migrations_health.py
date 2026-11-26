"""Postgres tracer, migration round trip, models vs migration, and /health with a live DB."""

from __future__ import annotations

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, select
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import AgentRun, RunSpan
from app.integrations.llm.records import LLMCallRecord
from app.main import create_app
from app.tracing.langfuse import InMemoryUnitCounter, LangfuseExporter, PgUnitCounter
from app.tracing.postgres import PostgresTracer
from tests.conftest import FAKE_GATEWAY_HOST, make_settings
from tests.db.conftest import alembic_config

INFRA_TABLES = {
    "jobs",
    "actions",
    "agent_runs",
    "run_spans",
    "llm_calls",
    "metric_events",
    "cache_entries",
}


def test_postgres_tracer_writes_every_run(engine: Engine, test_scrubber: object) -> None:
    tracer = PostgresTracer(engine)
    run = tracer.start_run("eval", ticket_key="CD-3", graph_version="g0")
    with tracer.span(run, "triage", "node", {"endpoint": f"https://{FAKE_GATEWAY_HOST}/v1"}):
        pass
    tracer.record_llm_call(
        run,
        LLMCallRecord(
            role="triage",
            provider="bifrost",
            model="gemma3-12b",
            prompt_version="triage.classify@1",
            budget_key="batch:eval-1",
            status="ok",
            tokens_in=100,
            tokens_out=20,
            latency_ms=300,
        ),
    )
    tracer.finish_run(run, mode="draft", outcome="drafted")
    with Session(engine) as session:
        stored = session.get(AgentRun, run.id)
        spans = list(session.scalars(select(RunSpan).order_by(RunSpan.started_at)))
    assert stored is not None
    assert (stored.source, stored.mode, stored.tokens_in, stored.tokens_out) == (
        "eval",
        "draft",
        100,
        20,
    )
    assert stored.finished_at is not None
    assert {s.kind for s in spans} == {"node", "llm"}
    node = next(s for s in spans if s.kind == "node")
    assert FAKE_GATEWAY_HOST not in node.attributes_redacted["endpoint"]


def test_pg_unit_counter_sums_this_month(engine: Engine) -> None:
    from datetime import UTC, datetime

    counter = PgUnitCounter(engine)
    now = datetime.now(UTC)
    counter.add(5, now)
    counter.add(7, now)
    assert counter.used_this_month(now) == 12


def test_eval_runs_are_stored_but_not_exported(engine: Engine) -> None:
    exporter = LangfuseExporter(
        host="https://langfuse.example.test",
        public_key="pk",
        secret_key="sk",
        monthly_unit_cap=100,
        counter=InMemoryUnitCounter(),
    )
    tracer = PostgresTracer(engine, exporter=exporter)
    run = tracer.start_run("replay")
    tracer.finish_run(run)
    assert exporter.counter.used_this_month(run.started_at) == 0  # type: ignore[attr-defined]
    with Session(engine) as session:
        assert session.get(AgentRun, run.id) is not None


def test_models_match_the_migration(engine: Engine) -> None:
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_migration_round_trip(db_url: str, engine: Engine) -> None:
    cfg = alembic_config(db_url)
    command.downgrade(cfg, "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    command.upgrade(cfg, "head")
    assert set(inspect(engine).get_table_names()) >= INFRA_TABLES


def test_health_ok_with_a_live_database(db_url: str) -> None:
    app = create_app(make_settings(database_url=db_url))
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": "ok"}
    assert response.headers["X-Trace-Id"]
