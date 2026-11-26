"""Guarded transport: every HTTP attempt passes the budget check, the circuit breaker, the
concurrency limiter and the retry policy, in that order. Shared by `LLMClient` and the probe."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import (
    BudgetGuard,
    BudgetScope,
    billable_output_tokens,
    estimate_tokens,
)
from app.integrations.llm.errors import ProviderError
from app.integrations.llm.limiter import ConcurrencyLimiter
from app.integrations.llm.provider import ChatProvider, ChatRequest, ChatResponse
from app.integrations.llm.retry import RetryPolicy


@dataclass
class CallStats:
    """Accumulates usage across every attempt of one logical call."""

    attempts: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    upstream_latency_ms: int | None = None
    resolved_model: str | None = None
    responses: int = 0
    header_names: set[str] = field(default_factory=set)
    # True when reported usage left out reasoning and tokens_out was estimated from text.
    usage_estimated: bool = False

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def retries(self) -> int:
        return max(self.attempts - 1, 0)

    def add(self, response: ChatResponse) -> None:
        self.responses += 1
        self.tokens_in += response.tokens_in
        billable = billable_output_tokens(response.tokens_out, response.content, response.reasoning)
        if billable > response.tokens_out:
            self.usage_estimated = True
        self.tokens_out += billable
        self.latency_ms += response.latency_ms
        if response.upstream_latency_ms is not None:
            self.upstream_latency_ms = (
                self.upstream_latency_ms or 0
            ) + response.upstream_latency_ms
        if response.resolved_model:
            self.resolved_model = response.resolved_model
        self.header_names.update(response.headers.keys())


class GuardedTransport:
    def __init__(
        self,
        provider: ChatProvider,
        *,
        limiter: ConcurrencyLimiter,
        retry: RetryPolicy,
        breaker: CircuitBreaker,
        budget: BudgetGuard,
    ) -> None:
        self.provider = provider
        self.limiter = limiter
        self.retry = retry
        self.breaker = breaker
        self.budget = budget

    @property
    def provider_name(self) -> str:
        return self.provider.name

    def send(self, request: ChatRequest, scope: BudgetScope, stats: CallStats) -> ChatResponse:
        """Send one request with retries. Raises `BudgetExceeded`, `CircuitOpen`,
        `LimiterTimeout` or the last `ProviderError`."""
        estimate = estimate_tokens(
            request.messages, max_tokens=request.max_tokens, tools=request.tools
        )
        attempt = 0
        while True:
            attempt += 1
            # Tokens spent earlier in this logical call aren't in the ledger yet: count them.
            self.budget.check(scope, estimate + stats.tokens)
            self.breaker.before_call()
            stats.attempts += 1
            try:
                with self.limiter.slot():
                    response = self.provider.chat(request)
            except ProviderError as err:
                if err.retryable:
                    self.breaker.record_failure()
                else:
                    self.breaker.record_success()  # the gateway answered; it's up
                if self.retry.should_retry(attempt, err):
                    self.retry.sleep(self.retry.delay_for(attempt, err))
                    continue
                raise
            except BaseException:
                self.breaker.release_trial()
                raise
            self.breaker.record_success()
            stats.add(response)
            return response
