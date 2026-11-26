"""Exponential backoff with full jitter, shared by the job queue and the LLM retry policy."""

from __future__ import annotations

import random
from collections.abc import Callable


def full_jitter(
    attempt: int,
    *,
    base_s: float,
    cap_s: float,
    rng: Callable[[], float] = random.random,
) -> float:
    """Delay before retry `attempt` (1-based): uniform in [0, min(cap, base * 2**(attempt-1))]."""
    exponent = max(attempt - 1, 0)
    ceiling = min(cap_s, base_s * float(2**exponent))  # int ** int is typed Any
    return rng() * ceiling
