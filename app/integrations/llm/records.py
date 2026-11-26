"""One `llm_calls` row per logical LLM call (SPEC §30 "Records"). The same table is the budget
ledger: usage = SUM(tokens_in + tokens_out) per `budget_key`, which is safe across processes."""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Literal, Protocol, runtime_checkable

from sqlalchemy import Engine, func, insert, select

from app.db.models import LLMCall

log = logging.getLogger(__name__)

CallStatus = Literal["ok", "invalid_output", "error", "budget_exceeded", "circuit_open"]


@dataclass
class LLMCallRecord:
    role: str
    provider: str
    model: str
    prompt_version: str
    budget_key: str
    status: CallStatus
    resolved_model: str | None = None
    structured_mode: str | None = None
    tool_mode: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    upstream_latency_ms: int | None = None
    retries: int = 0
    error_kind: str | None = None
    run_id: uuid.UUID | None = None
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class CallRecorder(Protocol):
    def record(self, rec: LLMCallRecord) -> None: ...


@runtime_checkable
class BudgetLedger(Protocol):
    def used(self, budget_key: str) -> int: ...


class InMemoryCallRecorder:
    """Recorder + ledger for tests and for runs without a database."""

    def __init__(self) -> None:
        self.records: list[LLMCallRecord] = []
        self._lock = threading.Lock()

    def record(self, rec: LLMCallRecord) -> None:
        with self._lock:
            self.records.append(rec)

    def used(self, budget_key: str) -> int:
        with self._lock:
            return sum(
                r.tokens_in + r.tokens_out for r in self.records if r.budget_key == budget_key
            )


class PgCallRecorder:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def record(self, rec: LLMCallRecord) -> None:
        try:
            with self.engine.begin() as conn:
                conn.execute(insert(LLMCall).values(**asdict(rec)))
        except Exception:
            # The call already happened; losing its row must not crash the caller.
            log.exception("failed to record llm_call", extra={"budget_key": rec.budget_key})

    def used(self, budget_key: str) -> int:
        stmt = select(func.coalesce(func.sum(LLMCall.tokens_in + LLMCall.tokens_out), 0)).where(
            LLMCall.budget_key == budget_key
        )
        with self.engine.connect() as conn:
            return int(conn.execute(stmt).scalar_one())
