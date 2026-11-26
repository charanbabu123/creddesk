"""Transport retry policy: exponential backoff with full jitter on 429, 5xx, timeouts and connection
errors, honoring `Retry-After` (SPEC §30). Bifrost does not retry vLLM by default
(https://docs.getbifrost.ai/features/retries-and-fallbacks), so retries live here."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from app.core.backoff import full_jitter
from app.integrations.llm.errors import ProviderError


@dataclass
class RetryPolicy:
    max_attempts: int = 4
    base_s: float = 1.0
    cap_s: float = 30.0
    max_retry_after_s: float = 120.0
    sleep: Callable[[float], None] = field(default=time.sleep)
    rng: Callable[[], float] = field(default=random.random)

    def should_retry(self, attempt: int, error: ProviderError) -> bool:
        """`attempt` is the 1-based number of the attempt that just failed."""
        return error.retryable and attempt < self.max_attempts

    def delay_for(self, attempt: int, error: ProviderError) -> float:
        if error.retry_after_s is not None:
            return min(error.retry_after_s, self.max_retry_after_s)
        return full_jitter(attempt, base_s=self.base_s, cap_s=self.cap_s, rng=self.rng)
