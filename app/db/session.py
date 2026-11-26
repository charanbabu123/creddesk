"""Sync SQLAlchemy engine and session helpers (psycopg 3; async psycopg doesn't run on Windows'
default event loop, ADR-000 R28)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

_engines: dict[str, Engine] = {}
_lock = threading.Lock()


def make_engine(url: str, *, connect_timeout_s: int = 5, pool_size: int = 5) -> Engine:
    """A new engine. `pool_pre_ping` survives Postgres restarts; short connect timeout."""
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=10,
        connect_args={"connect_timeout": connect_timeout_s},
    )


def get_engine(url: str | None = None) -> Engine:
    """Process-wide engine per URL (defaults to `DATABASE_URL`)."""
    if url is None:
        from app.core.settings import get_settings

        url = get_settings().database_url
    with _lock:
        engine = _engines.get(url)
        if engine is None:
            engine = make_engine(url)
            _engines[url] = engine
        return engine


@contextmanager
def session_scope(engine: Engine | None = None) -> Iterator[Session]:
    """A session that commits on success and rolls back on error."""
    factory = sessionmaker(bind=engine or get_engine(), expire_on_commit=False)
    session = factory()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def db_is_up(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
