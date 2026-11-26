"""Idempotent side effects, advisory-lock slots, the llm_calls ledger and alert dedupe."""

from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.core.alerts import Alerter
from app.core.prompts import load_prompt
from app.db.models import Action, LLMCall
from app.db.session import make_engine
from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import BudgetGuard, BudgetScope
from app.integrations.llm.capabilities import CapabilityRegistry
from app.integrations.llm.client import LLMClient
from app.integrations.llm.errors import BudgetExceeded
from app.integrations.llm.fake import FakeProvider, reply
from app.integrations.llm.limiter import PgSlotLimiter
from app.integrations.llm.records import PgCallRecorder
from app.integrations.llm.retry import RetryPolicy
from app.integrations.llm.roles import RoleMap
from app.integrations.llm.transport import GuardedTransport
from app.integrations.slack.client import FakeSlackClient
from app.queue.actions import action_key, run_once
from tests.conftest import make_settings
from tests.unit.llm_helpers import GEMMA, QWEN, Answer

GOOD = '{"city": "Paris", "population_millions": 2.1}'


# ---------------------------------------------------------------- actions


def test_side_effect_runs_once_per_key(engine: Engine) -> None:
    calls: list[str] = []
    key = action_key("CD-7", "jsm_comment", "evt-1")

    def post() -> str:
        calls.append("posted")
        return "comment-123"

    first = run_once(engine, key, "jsm_comment", "CD-7", post)
    second = run_once(engine, key, "jsm_comment", "CD-7", post)
    assert calls == ["posted"]
    assert (first.executed, second.executed) == (True, False)
    assert second.response_ref == "comment-123"


def test_failed_side_effect_is_retried_later(engine: Engine) -> None:
    attempts: list[int] = []

    def flaky() -> str:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("jsm 503")
        return "ok"

    with pytest.raises(RuntimeError):
        run_once(engine, "k1", "jsm_comment", "CD-8", flaky)
    with Session(engine) as session:
        assert session.get(Action, "k1").status == "failed"  # type: ignore[union-attr]
    assert run_once(engine, "k1", "jsm_comment", "CD-8", flaky).executed
    assert len(attempts) == 2


def test_concurrent_runs_of_one_key_execute_once(engine: Engine, db_url: str) -> None:
    calls: list[int] = []
    lock = threading.Lock()

    def slow() -> str:
        time.sleep(0.1)
        with lock:
            calls.append(1)
        return "ref"

    engines = [make_engine(db_url) for _ in range(3)]
    threads = [
        threading.Thread(target=run_once, args=(e, "same-key", "slack", None, slow))
        for e in engines
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for e in engines:
        e.dispose()
    assert calls == [1]


def test_alerts_are_deduplicated_across_alerter_instances(engine: Engine) -> None:
    slack = FakeSlackClient()
    assert Alerter(slack, engine).alert_once("budget:daily:2026-11-26", "over budget")
    assert not Alerter(slack, engine).alert_once("budget:daily:2026-11-26", "over budget")
    assert len(slack.messages) == 1


def test_failed_alerts_are_not_marked_sent(engine: Engine) -> None:
    alerter = Alerter(FakeSlackClient(fail=True), engine)
    assert not alerter.alert_once("k", "x")
    alerter.slack = FakeSlackClient()
    assert alerter.alert_once("k", "x")


# ---------------------------------------------------------------- advisory-lock limiter


def test_pg_slots_never_exceed_n_across_processes(db_url: str) -> None:
    engines = [make_engine(db_url), make_engine(db_url)]  # two "processes"
    limiters = [PgSlotLimiter(e, 2, poll_s=0.01) for e in engines]
    active = 0
    peak = 0
    done = 0
    lock = threading.Lock()

    def work(limiter: PgSlotLimiter) -> None:
        nonlocal active, peak, done
        with limiter.slot():
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
                done += 1

    threads = [threading.Thread(target=work, args=(limiters[i % 2],)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    for e in engines:
        e.dispose()
    assert done == 8
    assert peak == 2


def test_pg_slot_is_released_when_the_body_raises(engine: Engine) -> None:
    limiter = PgSlotLimiter(engine, 1, timeout_s=1, poll_s=0.01)
    with pytest.raises(RuntimeError), limiter.slot():
        raise RuntimeError("boom")
    with limiter.slot():
        pass


# ---------------------------------------------------------------- llm_calls ledger


def pg_client(engine: Engine, steps: list[object]) -> tuple[LLMClient, FakeProvider]:
    provider = FakeProvider(steps)  # type: ignore[arg-type]
    recorder = PgCallRecorder(engine)
    transport = GuardedTransport(
        provider,
        limiter=PgSlotLimiter(engine, 2),
        retry=RetryPolicy(sleep=lambda s: None),
        breaker=CircuitBreaker(),
        budget=BudgetGuard(recorder),
    )
    client = LLMClient(
        transport,
        RoleMap(make_settings()),
        CapabilityRegistry({"qwen3-14b": QWEN, "gemma3-12b": GEMMA}),
        recorder,
    )
    return client, provider


def test_one_llm_calls_row_per_logical_call(engine: Engine) -> None:
    client, _ = pg_client(engine, [reply("bad", tokens_in=10, tokens_out=5), reply(GOOD)])
    scope = BudgetScope.batch("job-42", 100_000)
    client.structured("reasoning", load_prompt("smoke.extract"), "hi", Answer, scope)
    with Session(engine) as session:
        [row] = list(session.scalars(select(LLMCall)))
    assert (row.budget_key, row.status, row.retries) == ("batch:job-42", "ok", 1)
    assert (row.tokens_in, row.tokens_out) == (30, 15)
    assert row.prompt_version == load_prompt("smoke.extract").tag
    assert row.structured_mode == "json_schema"
    assert row.model == "qwen3-14b"


def test_budget_is_shared_through_the_database(engine: Engine) -> None:
    scope = BudgetScope.batch("shared", 400)
    first, _ = pg_client(engine, [reply(GOOD, tokens_in=300, tokens_out=50)])
    first.structured("reasoning", load_prompt("smoke.extract"), "hi", Answer, scope, max_tokens=10)
    second, provider = pg_client(engine, [reply(GOOD)])  # another process, same ledger
    with pytest.raises(BudgetExceeded):
        second.structured(
            "reasoning", load_prompt("smoke.extract"), "hi", Answer, scope, max_tokens=100
        )
    assert provider.calls == 0
    with Session(engine) as session:
        statuses = list(session.scalars(select(LLMCall.status).order_by(LLMCall.id)))
        used = session.scalar(
            select(func.sum(LLMCall.tokens_in + LLMCall.tokens_out)).where(
                LLMCall.budget_key == scope.key
            )
        )
    assert statuses == ["ok", "budget_exceeded"]
    assert used == 350
