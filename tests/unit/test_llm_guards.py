"""Retry/backoff, circuit breaker, budgets and the in-process limiter."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime

import pytest

from app.core.backoff import full_jitter
from app.core.prompts import load_prompt
from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import BudgetScope, estimate_tokens
from app.integrations.llm.errors import CircuitOpen, LimiterTimeout, ProviderError
from app.integrations.llm.fake import reply
from app.integrations.llm.limiter import CompositeLimiter, ThreadLimiter
from app.integrations.llm.retry import RetryPolicy
from tests.unit.llm_helpers import BIG_BUDGET, Answer, harness

PROMPT = load_prompt("smoke.extract")
GOOD = '{"city": "Paris", "population_millions": 2.1}'


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------- retry


def test_full_jitter_is_bounded_and_capped() -> None:
    assert full_jitter(1, base_s=1, cap_s=30, rng=lambda: 1.0) == 1.0
    assert full_jitter(3, base_s=1, cap_s=30, rng=lambda: 1.0) == 4.0
    assert full_jitter(10, base_s=1, cap_s=30, rng=lambda: 1.0) == 30.0
    assert full_jitter(3, base_s=1, cap_s=30, rng=lambda: 0.25) == 1.0


def test_retry_after_is_honored_on_429() -> None:
    limited = ProviderError("rate_limit", "slow down", status=429, retry_after_s=3.0)
    h = harness([limited, reply(GOOD)])
    h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.sleeps == [3.0]
    assert h.recorder.records[0].retries == 1


def test_server_errors_back_off_with_full_jitter() -> None:
    boom = ProviderError("server", "upstream 503", status=503)
    h = harness([boom, boom, reply(GOOD)])
    h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.sleeps == [0.5, 1.0]  # rng=0.5: 0.5*1, 0.5*2


def test_timeouts_and_connection_errors_are_retried() -> None:
    h = harness([ProviderError("timeout", "t"), ProviderError("connection", "c"), reply(GOOD)])
    h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.provider.calls == 3


def test_non_retryable_errors_are_not_retried() -> None:
    h = harness([ProviderError("auth", "bad key", status=401)])
    with pytest.raises(ProviderError):
        h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.provider.calls == 1
    assert h.sleeps == []


def test_retries_stop_after_max_attempts() -> None:
    boom = ProviderError("server", "down", status=502)
    h = harness([boom] * 10)
    with pytest.raises(ProviderError):
        h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.provider.calls == RetryPolicy().max_attempts
    [rec] = h.recorder.records
    assert (rec.status, rec.error_kind, rec.retries) == ("error", "server", 3)


def test_retry_after_is_capped() -> None:
    policy = RetryPolicy(max_retry_after_s=10)
    err = ProviderError("rate_limit", "x", retry_after_s=500)
    assert policy.delay_for(1, err) == 10


# ---------------------------------------------------------------- breaker


def test_breaker_opens_after_five_consecutive_failures() -> None:
    opened: list[int] = []
    breaker = CircuitBreaker(clock=FakeClock(), on_open=opened.append)
    for _ in range(4):
        breaker.record_failure()
    breaker.before_call()  # still closed
    breaker.record_failure()
    assert breaker.state == "open"
    assert opened == [5]
    with pytest.raises(CircuitOpen):
        breaker.before_call()


def test_success_resets_the_failure_count() -> None:
    breaker = CircuitBreaker(clock=FakeClock())
    for _ in range(4):
        breaker.record_failure()
    breaker.record_success()
    for _ in range(4):
        breaker.record_failure()
    assert breaker.state == "closed"


def test_half_open_allows_one_trial_then_closes_on_success() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(clock=clock, cooldown_s=60)
    for _ in range(5):
        breaker.record_failure()
    clock.now += 59
    with pytest.raises(CircuitOpen):
        breaker.before_call()
    clock.now += 2
    breaker.before_call()  # the trial
    assert breaker.state == "half_open"
    with pytest.raises(CircuitOpen):
        breaker.before_call()  # only one trial at a time
    breaker.record_success()
    assert breaker.state == "closed"
    breaker.before_call()


def test_half_open_failure_reopens_without_a_second_alert() -> None:
    clock = FakeClock()
    opened: list[int] = []
    breaker = CircuitBreaker(clock=clock, cooldown_s=60, on_open=opened.append)
    for _ in range(5):
        breaker.record_failure()
    clock.now += 61
    breaker.before_call()
    breaker.record_failure()
    assert breaker.state == "open"
    assert opened == [5]
    with pytest.raises(CircuitOpen):
        breaker.before_call()


def test_transport_failures_trip_the_breaker_and_then_skip_the_provider() -> None:
    breaker = CircuitBreaker(threshold=2, clock=FakeClock())
    boom = ProviderError("server", "down", status=500)
    h = harness(
        [boom] * 5, breaker=breaker, retry=RetryPolicy(max_attempts=1, sleep=lambda s: None)
    )
    for _ in range(2):
        with pytest.raises(ProviderError):
            h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    with pytest.raises(CircuitOpen):
        h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    assert h.provider.calls == 2


def test_a_400_counts_as_the_gateway_being_up() -> None:
    breaker = CircuitBreaker(threshold=2, clock=FakeClock())
    breaker.record_failure()
    h = harness(
        [ProviderError("auth", "no", status=401)],
        breaker=breaker,
        retry=RetryPolicy(max_attempts=1, sleep=lambda s: None),
    )
    with pytest.raises(ProviderError):
        h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    breaker.record_failure()
    assert breaker.state == "closed"


# ---------------------------------------------------------------- budgets


def test_budget_keys() -> None:
    late = datetime(2026, 11, 26, 23, 59, tzinfo=UTC)
    assert BudgetScope.live(100, now=late) == BudgetScope("daily:2026-11-26", 100)
    assert BudgetScope.batch("eval-full-1", 50) == BudgetScope("batch:eval-full-1", 50)
    with pytest.raises(ValueError, match="whitespace"):
        BudgetScope.batch("has space", 50)


def test_unreported_reasoning_is_still_charged() -> None:
    reasoning = "r" * 700  # ~200 tokens by the chars / 3.5 rule
    h = harness(
        [reply('{"city": "Paris", "population_millions": 2}', tokens_out=20, reasoning=reasoning)]
    )
    h.client.structured("reasoning", PROMPT, "hi", Answer, BIG_BUDGET)
    [rec] = h.recorder.records
    assert rec.tokens_out >= 200
    assert h.recorder.used(BIG_BUDGET.key) == rec.tokens_in + rec.tokens_out


def test_reported_usage_wins_when_it_is_larger() -> None:
    from app.integrations.llm.budget import billable_output_tokens

    assert billable_output_tokens(500, "short", "brief") == 500
    assert billable_output_tokens(20, None, None) == 20
    assert billable_output_tokens(20, "x" * 35, "y" * 350) == 110


def test_estimate_is_conservative() -> None:
    messages = [{"role": "user", "content": "x" * 350}]
    assert estimate_tokens(messages) >= 100
    assert estimate_tokens(messages, max_tokens=50) == estimate_tokens(messages) + 50


# ---------------------------------------------------------------- limiter


def _max_concurrency(limiter: ThreadLimiter | CompositeLimiter, threads: int) -> int:
    active = 0
    peak = 0
    lock = threading.Lock()

    def work() -> None:
        nonlocal active, peak
        with limiter.slot():
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1

    pool = [threading.Thread(target=work) for _ in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    return peak


def test_thread_limiter_never_exceeds_n() -> None:
    assert _max_concurrency(ThreadLimiter(2), threads=8) == 2


def test_composite_limiter_takes_the_strictest() -> None:
    assert _max_concurrency(CompositeLimiter([ThreadLimiter(3), ThreadLimiter(1)]), 4) == 1


def test_thread_limiter_times_out() -> None:
    limiter = ThreadLimiter(1, timeout_s=0.05)
    with limiter.slot(), pytest.raises(LimiterTimeout), limiter.slot():
        pass
