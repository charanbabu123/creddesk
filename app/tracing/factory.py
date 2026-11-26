"""Builds the production tracer: Postgres always, Langfuse only when keys are set."""

from __future__ import annotations

from sqlalchemy import Engine

from app.core.settings import Settings
from app.tracing.langfuse import LangfuseExporter, PgUnitCounter
from app.tracing.postgres import PostgresTracer


def build_tracer(settings: Settings, engine: Engine) -> PostgresTracer:
    exporter = LangfuseExporter(
        host=settings.langfuse_host,
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key.get_secret_value(),
        monthly_unit_cap=settings.langfuse_monthly_unit_cap,
        counter=PgUnitCounter(engine),
    )
    return PostgresTracer(engine, exporter=exporter if exporter.enabled else None)
