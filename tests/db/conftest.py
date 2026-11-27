"""DB tests: a `creddesk_test` database on the compose Postgres, migrated to head once per session
and truncated before each test. Skipped if Postgres is unreachable, unless CREDDESK_REQUIRE_DB=1."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import OperationalError

from app.core.settings import Settings
from app.db.base import Base
from app.db.session import make_engine

# CREDDESK_TEST_DB lets parallel runs use separate databases (the fixture drops and recreates it).
TEST_DB = os.environ.get("CREDDESK_TEST_DB", "creddesk_test")
REPO_ROOT = Path(__file__).resolve().parents[2]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if Path(str(item.fspath)).parent.name == "db":
            item.add_marker(pytest.mark.db)


def alembic_config(url: str) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = url
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def db_url() -> Iterator[str]:
    base = make_url(os.environ.get("DATABASE_URL") or Settings().database_url)
    url = base.set(database=TEST_DB).render_as_string(hide_password=False)
    admin = create_engine(
        base.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)"))
            conn.execute(text(f"CREATE DATABASE {TEST_DB}"))
    except OperationalError as exc:
        admin.dispose()
        reason = f"Postgres unreachable ({type(exc.orig).__name__}); run `docker compose up -d`"
        if os.environ.get("CREDDESK_REQUIRE_DB") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    command.upgrade(alembic_config(url), "head")
    yield url
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)"))
    admin.dispose()


@pytest.fixture(scope="session")
def engine(db_url: str) -> Iterator[Engine]:
    eng = make_engine(db_url)
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def _clean_tables(engine: Engine) -> None:
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
