"""Wires the real LLM stack from settings: provider, limiter, retry, breaker, budget, records."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Engine

from app.core.alerts import Alerter
from app.core.settings import Settings, get_settings
from app.db.session import db_is_up, get_engine
from app.guardrails.llm_guard import PIIGuardProvider
from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import BudgetGuard
from app.integrations.llm.capabilities import CAPABILITIES_PATH, CapabilityRegistry
from app.integrations.llm.client import LLMClient
from app.integrations.llm.limiter import (
    CompositeLimiter,
    ConcurrencyLimiter,
    PgSlotLimiter,
    ThreadLimiter,
)
from app.integrations.llm.provider import BifrostProvider
from app.integrations.llm.records import CallRecorder, InMemoryCallRecorder, PgCallRecorder
from app.integrations.llm.retry import RetryPolicy
from app.integrations.llm.roles import RoleMap
from app.integrations.llm.transport import GuardedTransport
from app.integrations.slack.client import build_slack_client
from app.tracing.base import Tracer


@dataclass
class LLMStack:
    settings: Settings
    provider: BifrostProvider
    transport: GuardedTransport
    client: LLMClient
    recorder: CallRecorder
    alerter: Alerter
    engine: Engine | None


def build_llm_stack(
    settings: Settings | None = None,
    *,
    use_db: bool = True,
    tracer: Tracer | None = None,
    capabilities_path: Path = CAPABILITIES_PATH,
) -> LLMStack:
    settings = settings or get_settings()
    engine: Engine | None = None
    if use_db:
        candidate = get_engine(settings.database_url)
        engine = candidate if db_is_up(candidate) else None

    provider = BifrostProvider(
        settings.gateway_api_base,
        settings.bifrost_api_key.get_secret_value(),
        timeout_s=settings.bifrost_timeout_s,
    )
    alerter = Alerter(build_slack_client(settings.slack_webhook_url.get_secret_value()), engine)
    recorder: CallRecorder
    recorder = PgCallRecorder(engine) if engine is not None else InMemoryCallRecorder()
    ledger = recorder if isinstance(recorder, PgCallRecorder | InMemoryCallRecorder) else None
    if ledger is None:  # pragma: no cover - both recorders are ledgers
        raise TypeError("recorder must also be a budget ledger")

    n = settings.bifrost_max_concurrency
    limiter: ConcurrencyLimiter = ThreadLimiter(n)
    if engine is not None:
        limiter = CompositeLimiter([ThreadLimiter(n), PgSlotLimiter(engine, n)])

    breaker = CircuitBreaker(
        on_open=lambda failures: alerter.alert(
            f":rotating_light: CredDesk LLM circuit opened after {failures} consecutive gateway "
            "failures. LLM calls are paused and tickets are routed to humans."
        )
    )
    # The PII tripwire is on by default (CLAUDE.md rule 3): every request through the transport
    # is checked, whichever caller built it. `stack.provider` stays the raw provider for the
    # probe's model listing and streaming checks, which send synthetic prompts only.
    transport = GuardedTransport(
        PIIGuardProvider(provider),
        limiter=limiter,
        retry=RetryPolicy(),
        breaker=breaker,
        budget=BudgetGuard(ledger, alert=alerter.alert_once),
    )
    client = LLMClient(
        transport,
        RoleMap(settings),
        CapabilityRegistry.load(capabilities_path),
        recorder,
        reasoning_thinking=settings.reasoning_thinking,
        tracer=tracer,
    )
    return LLMStack(settings, provider, transport, client, recorder, alerter, engine)
