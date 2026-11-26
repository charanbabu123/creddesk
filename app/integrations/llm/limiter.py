"""Concurrency limits for the shared GPUs (SPEC §30, `BIFROST_MAX_CONCURRENCY`).

- `ThreadLimiter`: in-process semaphore.
- `PgSlotLimiter`: N Postgres advisory-lock slots, so the API and every worker together never exceed
  N in-flight calls. Session-level advisory locks are released by Postgres when a process dies.
- `CompositeLimiter`: thread slot first (cheap), then a Postgres slot.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from typing import Protocol, runtime_checkable

from sqlalchemy import Engine, text

from app.integrations.llm.errors import LimiterTimeout

# Advisory-lock namespace for LLM slots ("CDLM" as int32).
LLM_SLOT_NAMESPACE = 0x43444C4D


@runtime_checkable
class ConcurrencyLimiter(Protocol):
    def slot(self) -> AbstractContextManager[None]: ...


class ThreadLimiter:
    def __init__(self, n: int, *, timeout_s: float = 300.0) -> None:
        self.n = n
        self._sem = threading.BoundedSemaphore(n)
        self._timeout_s = timeout_s

    @contextmanager
    def slot(self) -> Iterator[None]:
        if not self._sem.acquire(timeout=self._timeout_s):
            raise LimiterTimeout(f"no LLM slot free within {self._timeout_s}s")
        try:
            yield
        finally:
            self._sem.release()


class PgSlotLimiter:
    def __init__(
        self,
        engine: Engine,
        n: int,
        *,
        timeout_s: float = 300.0,
        poll_s: float = 0.05,
        namespace: int = LLM_SLOT_NAMESPACE,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.engine = engine
        self.n = n
        self._timeout_s = timeout_s
        self._poll_s = poll_s
        self._namespace = namespace
        self._sleep = sleep
        self._clock = clock

    @contextmanager
    def slot(self) -> Iterator[None]:
        conn = self.engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        acquired: int | None = None
        try:
            deadline = self._clock() + self._timeout_s
            delay = self._poll_s
            while acquired is None:
                for index in random.sample(range(self.n), self.n):
                    got = conn.execute(
                        text("SELECT pg_try_advisory_lock(:ns, :slot)"),
                        {"ns": self._namespace, "slot": index},
                    ).scalar_one()
                    if got:
                        acquired = index
                        break
                if acquired is None:
                    if self._clock() >= deadline:
                        raise LimiterTimeout(f"no LLM slot free within {self._timeout_s}s")
                    self._sleep(delay * (0.5 + random.random()))  # noqa: S311 (jitter, not crypto)
                    delay = min(delay * 2, 1.0)
            yield
        finally:
            if acquired is not None:
                try:
                    conn.execute(
                        text("SELECT pg_advisory_unlock(:ns, :slot)"),
                        {"ns": self._namespace, "slot": acquired},
                    )
                except Exception:
                    conn.invalidate()  # closing the session frees its advisory locks
            conn.close()


class CompositeLimiter:
    def __init__(self, limiters: Sequence[ConcurrencyLimiter]) -> None:
        self._limiters = list(limiters)

    @contextmanager
    def slot(self) -> Iterator[None]:
        with ExitStack() as stack:
            for limiter in self._limiters:
                stack.enter_context(limiter.slot())
            yield
