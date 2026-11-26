"""Builders for LLMClient tests: fake provider, in-memory ledger, injectable sleep and clock."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import BudgetGuard, BudgetScope
from app.integrations.llm.capabilities import CapabilityRegistry, ModelCapabilities
from app.integrations.llm.client import LLMClient
from app.integrations.llm.fake import FakeProvider, Step
from app.integrations.llm.limiter import ThreadLimiter
from app.integrations.llm.records import InMemoryCallRecorder
from app.integrations.llm.retry import RetryPolicy
from app.integrations.llm.roles import RoleMap
from app.integrations.llm.transport import GuardedTransport
from tests.conftest import make_settings

QWEN = ModelCapabilities(
    gateway_name="vllm/qwen3-14b",
    structured_mode="json_schema",
    tool_mode="native",
    thinking_control="chat_template_kwargs",
    thinks_by_default=True,
    supports_seed=True,
    supports_logprobs=True,
    probed=True,
)
GEMMA = ModelCapabilities(
    gateway_name="vllm/gemma3-12b",
    structured_mode="json_object",
    tool_mode="json_actions",
    thinking_control="none",
    probed=True,
)

BIG_BUDGET = BudgetScope.batch("test", 1_000_000)


class Answer(BaseModel):
    city: str
    population_millions: float


class WeatherArgs(BaseModel):
    city: str


@dataclass
class Harness:
    client: LLMClient
    provider: FakeProvider
    recorder: InMemoryCallRecorder
    sleeps: list[float]
    alerts: list[tuple[str, str]] = field(default_factory=list)
    breaker: CircuitBreaker | None = None

    def system(self, index: int = -1) -> str:
        content = self.provider.requests[index].messages[0]["content"]
        assert isinstance(content, str)
        return content

    def last_user(self, index: int = -1) -> str:
        messages = self.provider.requests[index].messages
        user = [m for m in messages if m["role"] == "user"][-1]
        content = user["content"]
        assert isinstance(content, str)
        return content


def harness(
    steps: list[Step] | None = None,
    *,
    caps: dict[str, ModelCapabilities] | None = None,
    reasoning_thinking: bool = False,
    breaker: CircuitBreaker | None = None,
    retry: RetryPolicy | None = None,
    default: Step | None = None,
    **settings_overrides: Any,
) -> Harness:
    provider = FakeProvider(steps or [], default=default)
    recorder = InMemoryCallRecorder()
    sleeps: list[float] = []
    alerts: list[tuple[str, str]] = []
    seen_alert_keys: set[str] = set()

    def alert(key: str, text: str) -> None:
        if key not in seen_alert_keys:
            seen_alert_keys.add(key)
            alerts.append((key, text))

    breaker = breaker or CircuitBreaker()
    transport = GuardedTransport(
        provider,
        limiter=ThreadLimiter(2),
        retry=retry or RetryPolicy(sleep=sleeps.append, rng=lambda: 0.5),
        breaker=breaker,
        budget=BudgetGuard(recorder, alert=alert),
    )
    client = LLMClient(
        transport,
        RoleMap(make_settings(**settings_overrides)),
        CapabilityRegistry(caps if caps is not None else {"qwen3-14b": QWEN, "gemma3-12b": GEMMA}),
        recorder,
        reasoning_thinking=reasoning_thinking,
    )
    return Harness(client, provider, recorder, sleeps, alerts, breaker)
