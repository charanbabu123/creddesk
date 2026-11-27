"""PII tripwire in front of the LLM provider (CLAUDE.md rules 3 and 17).

`PIIGuardProvider` wraps any `ChatProvider` and runs the redaction core over every outgoing
request's messages, tool definitions and extra body, including repair retries the client builds
itself. A PII-shaped string means the request is refused before it leaves the process: `PIIBlocked`
is an `LLMError`, so callers fail closed. `build_llm_stack` installs it by default. Callers are
expected to send redacted text; this is the last line of defense, not the redaction step.
"""

from __future__ import annotations

from app.guardrails.redaction import PIIDetected, ensure_no_pii
from app.integrations.llm.errors import LLMError
from app.integrations.llm.provider import ChatProvider, ChatRequest, ChatResponse


class PIIBlocked(LLMError):
    def __init__(self, kinds: list[str]) -> None:
        super().__init__(f"request blocked: PII-shaped text ({', '.join(kinds)}) in an LLM request")
        self.kinds = kinds


class PIIGuardProvider:
    def __init__(self, inner: ChatProvider) -> None:
        self.inner = inner
        self.name = inner.name
        self.blocked = 0

    def chat(self, request: ChatRequest) -> ChatResponse:
        try:
            ensure_no_pii([request.messages, request.tools, request.extra_body])
        except PIIDetected as exc:
            self.blocked += 1
            raise PIIBlocked(exc.kinds) from None
        return self.inner.chat(request)
