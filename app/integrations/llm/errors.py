"""LLM error hierarchy. Every `LLMError` means "fail closed": callers downgrade auto -> draft ->
escalate (CLAUDE.md rule 9) and route to humans."""

from __future__ import annotations

from typing import Literal

ProviderErrorKind = Literal[
    "rate_limit",
    "server",
    "timeout",
    "connection",
    "bad_request",
    "context_length",
    "auth",
    "not_found",
    "other",
]

RETRYABLE_KINDS: frozenset[str] = frozenset({"rate_limit", "server", "timeout", "connection"})


class LLMError(Exception):
    """Base class: the LLM result is unavailable; route the work to a human."""


class ProviderError(LLMError):
    """A provider/transport failure, already mapped away from SDK exception types."""

    def __init__(
        self,
        kind: ProviderErrorKind,
        message: str,
        *,
        status: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind: ProviderErrorKind = kind
        self.status = status
        self.retry_after_s = retry_after_s

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE_KINDS

    @property
    def unsupported(self) -> bool:
        """A 400 that most likely means "this request feature isn't supported" (mode step-down)."""
        return self.kind == "bad_request"


class LLMOutputInvalid(LLMError):
    """The model's output failed validation after the allowed repair retries."""


class BudgetExceeded(LLMError):
    def __init__(self, budget_key: str, used: int, limit: int) -> None:
        super().__init__(f"token budget {budget_key} exceeded ({used}/{limit})")
        self.budget_key = budget_key
        self.used = used
        self.limit = limit


class CircuitOpen(LLMError):
    """The circuit breaker is open: LLM calls are paused and tickets go to humans."""


class LimiterTimeout(LLMError):
    """No concurrency slot became free in time."""
