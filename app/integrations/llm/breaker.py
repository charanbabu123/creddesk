"""Circuit breaker: opens after 5 consecutive transport failures, then lets one half-open trial
through after a cooldown. While open, calls raise `CircuitOpen` and tickets go to humans."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Literal

from app.integrations.llm.errors import CircuitOpen

State = Literal["closed", "open", "half_open"]


class CircuitBreaker:
    def __init__(
        self,
        *,
        threshold: int = 5,
        cooldown_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        on_open: Callable[[int], None] | None = None,
    ) -> None:
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._on_open = on_open
        self._lock = threading.Lock()
        self._state: State = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False

    @property
    def state(self) -> State:
        with self._lock:
            return self._state

    def before_call(self) -> None:
        with self._lock:
            if self._state == "closed":
                return
            if self._state == "open":
                if self._clock() - self._opened_at < self.cooldown_s:
                    raise CircuitOpen("LLM circuit open; routing to humans")
                self._state = "half_open"
                self._trial_in_flight = True
                return
            if self._trial_in_flight:
                raise CircuitOpen("LLM circuit half-open; trial call in flight")
            self._trial_in_flight = True

    def record_success(self) -> None:
        with self._lock:
            self._state = "closed"
            self._failures = 0
            self._trial_in_flight = False

    def record_failure(self) -> None:
        opened = False
        with self._lock:
            self._failures += 1
            self._trial_in_flight = False
            if self._state == "half_open" or (
                self._state == "closed" and self._failures >= self.threshold
            ):
                opened = self._state == "closed"
                self._state = "open"
                self._opened_at = self._clock()
            failures = self._failures
        if opened and self._on_open is not None:
            self._on_open(failures)

    def release_trial(self) -> None:
        """A call ended without a verdict (e.g. a local bug): free the half-open trial slot."""
        with self._lock:
            self._trial_in_flight = False
