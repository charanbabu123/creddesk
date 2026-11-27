"""Builds the configured embedder from settings (EMBEDDINGS_PROVIDER: bifrost | fastembed | fake).

The gateway embedder shares the LLM stack's concurrency limiter (one cap for the whole gateway),
ledger and alerter, but has its own circuit breaker: a failing chat model must not stop embeddings,
and the other way round.
"""

from __future__ import annotations

from app.core.settings import Settings, get_settings
from app.integrations.embeddings.base import Embedder, FakeEmbedder, FastEmbedEmbedder
from app.integrations.embeddings.config import check_settings, load_embedding_file
from app.integrations.embeddings.gateway import BifrostEmbeddingsProvider, GatewayEmbedder
from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import BudgetGuard, BudgetScope
from app.integrations.llm.factory import build_llm_stack
from app.integrations.llm.records import InMemoryCallRecorder, PgCallRecorder
from app.integrations.llm.retry import RetryPolicy


def build_embedder(
    settings: Settings | None = None,
    *,
    use_db: bool = True,
    scope: BudgetScope | None = None,
) -> Embedder:
    settings = settings or get_settings()
    provider = settings.embeddings_provider
    if provider == "fake":
        return FakeEmbedder(settings.embedding_dimension)
    if provider == "fastembed":
        return FastEmbedEmbedder()
    return build_gateway_embedder(settings, use_db=use_db, scope=scope)


def build_gateway_embedder(
    settings: Settings,
    *,
    use_db: bool = True,
    scope: BudgetScope | None = None,
) -> GatewayEmbedder:
    config = check_settings(settings, load_embedding_file())
    stack = build_llm_stack(settings, use_db=use_db)
    ledger = stack.recorder
    if not isinstance(ledger, PgCallRecorder | InMemoryCallRecorder):  # pragma: no cover
        raise TypeError("recorder must also be a budget ledger")
    alerter = stack.alerter
    breaker = CircuitBreaker(
        on_open=lambda failures: alerter.alert(
            f":rotating_light: CredDesk embedding circuit opened after {failures} consecutive "
            "gateway failures. KB search falls back to keyword-only."
        )
    )
    return GatewayEmbedder(
        BifrostEmbeddingsProvider(
            settings.gateway_api_base,
            settings.bifrost_api_key.get_secret_value(),
            timeout_s=settings.bifrost_timeout_s,
        ),
        config,
        limiter=stack.transport.limiter,
        retry=RetryPolicy(),
        breaker=breaker,
        budget=BudgetGuard(ledger, alert=alerter.alert_once),
        recorder=ledger,
        scope=scope or BudgetScope.live(settings.daily_token_budget),
        batch_size=settings.embedding_batch_size,
    )
