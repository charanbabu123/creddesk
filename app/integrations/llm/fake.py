"""Scripted fake chat provider for tests: no network."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from typing import Any

from app.integrations.llm.errors import ProviderError
from app.integrations.llm.provider import ChatRequest, ChatResponse, ToolCall

Step = ChatResponse | ProviderError | Callable[[ChatRequest], ChatResponse]


def reply(
    content: str | None,
    *,
    tokens_in: int = 20,
    tokens_out: int = 10,
    tool_calls: Iterable[tuple[str, str]] = (),
    model: str = "fake-model",
    headers: dict[str, str] | None = None,
    reasoning: str | None = None,
) -> ChatResponse:
    """Build a `ChatResponse`. `tool_calls` are (name, json-arguments) pairs."""
    return ChatResponse(
        content=content,
        tool_calls=[
            ToolCall(id=f"call_{i}", name=name, arguments=args)
            for i, (name, args) in enumerate(tool_calls)
        ],
        finish_reason="tool_calls" if tool_calls else "stop",
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        model=model,
        resolved_model=model,
        latency_ms=5,
        headers=headers or {},
        reasoning=reasoning,
    )


class FakeProvider:
    """Returns scripted steps in order; raises if the script runs out."""

    name = "fake"

    def __init__(self, steps: Iterable[Step] = (), *, default: Step | None = None) -> None:
        self._steps: list[Step] = list(steps)
        self._default = default
        self._lock = threading.Lock()
        self.requests: list[ChatRequest] = []

    def push(self, *steps: Step) -> None:
        with self._lock:
            self._steps.extend(steps)

    def chat(self, request: ChatRequest) -> ChatResponse:
        with self._lock:
            self.requests.append(request)
            if self._steps:
                step = self._steps.pop(0)
            elif self._default is not None:
                step = self._default
            else:
                raise AssertionError("FakeProvider script exhausted")
        if isinstance(step, ProviderError):
            raise step
        if isinstance(step, ChatResponse):
            return step
        return step(request)

    @property
    def calls(self) -> int:
        return len(self.requests)

    def last_request(self) -> ChatRequest:
        return self.requests[-1]

    def request_payloads(self) -> list[dict[str, Any]]:
        return [vars(r) for r in self.requests]
