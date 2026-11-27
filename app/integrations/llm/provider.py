"""Chat provider interface and the Bifrost implementation over the official `openai` SDK.

openai-python 3.x is built on `httpx2`; `http_client` must be an `httpx2.Client` (tests inject one
with `httpx2.MockTransport`). Doc refs:
- Client options, `with_raw_response`, exceptions, `max_retries=0`:
  https://github.com/openai/openai-python/blob/main/README.md
  https://github.com/openai/openai-python/blob/main/src/openai/_exceptions.py
- Bifrost: OpenAI-compatible route `<base>/v1/chat/completions`; vendor params in `extra_body` need
  `x-bf-passthrough-extra-params: true`; routing/latency response headers:
  https://docs.getbifrost.ai/providers/request-options
  https://docs.getbifrost.ai/providers/response-headers
- vLLM: reasoning text in `message.reasoning` (formerly `reasoning_content`), `/v1/models`
  `max_model_len`: https://docs.vllm.ai/en/stable/features/reasoning_outputs.html
Docs inform defaults only; the capability probe's results are the truth.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import openai

from app.core.scrub import scrub
from app.integrations.llm.errors import ProviderError, ProviderErrorKind

if TYPE_CHECKING:
    import httpx2

PASSTHROUGH_HEADER = "x-bf-passthrough-extra-params"
# Bifrost auto-attaches every configured MCP tool (and the MCP servers' instructions) to each chat
# request unless the request narrows the set. On 2026-11-26 the shared gateway gained MCP clients:
# gemma3-12b then failed with a vLLM 400 ("auto" tool choice requires a tool-call parser) and
# qwen3-14b was billed ~16,370 extra prompt tokens per call. CredDesk's LLM calls never use
# gateway-side tools (LLM tools are CredDesk's own read-only functions, CLAUDE.md rule 4), so every
# request names a client and a tool that match nothing. Non-empty values on purpose: an empty value
# also blocks all tools, but only while proxies forward empty headers; a blank list means "no
# filter" (all tools). Headers can only narrow what the gateway allows, never widen it.
# https://docs.getbifrost.ai/mcp/filtering.md
# https://raw.githubusercontent.com/maximhq/bifrost/main/transports/bifrost-http/lib/ctx.go
MCP_INCLUDE_CLIENTS_HEADER = "x-bf-mcp-include-clients"
MCP_INCLUDE_TOOLS_HEADER = "x-bf-mcp-include-tools"
NO_GATEWAY_TOOLS_HEADERS: dict[str, str] = {
    MCP_INCLUDE_CLIENTS_HEADER: "creddesk-none",
    MCP_INCLUDE_TOOLS_HEADER: "creddesk-none-none",
}
UPSTREAM_LATENCY_HEADER = "x-bifrost-upstream-latency-ms"
ROUTED_MODEL_HEADER = "x-bifrost-routing-info-model"
# Names the operator's upstream machine (seen: host labels and a private IP): dropped on receipt.
_DROPPED_HEADERS = frozenset({"x-bifrost-routing-info-provider"})

_CONTEXT_MARKERS = (
    "maximum context length",
    "context length",
    "max_model_len",
    "too many tokens",
    "prompt is too long",
    "longer than the maximum",
)


@dataclass
class ChatRequest:
    model: str
    messages: list[dict[str, Any]]
    temperature: float | None = None
    max_tokens: int | None = None
    response_format: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    seed: int | None = None
    logprobs: bool = False
    top_logprobs: int | None = None
    extra_body: dict[str, Any] | None = None
    timeout_s: float | None = None


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class TokenLogprob:
    token: str
    logprob: float
    top: list[tuple[str, float]] = field(default_factory=list)


@dataclass
class ChatResponse:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    model: str | None = None
    resolved_model: str | None = None
    upstream_latency_ms: int | None = None
    latency_ms: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    logprobs: list[TokenLogprob] | None = None
    # Reasoning text is never stored or logged; kept only so callers can detect it.
    reasoning: str | None = None


@dataclass
class StreamResult:
    text: str
    ttft_ms: int | None
    total_ms: int
    tokens_in: int | None
    tokens_out: int | None
    chunks: int


@runtime_checkable
class ChatProvider(Protocol):
    name: str

    def chat(self, request: ChatRequest) -> ChatResponse: ...


def _status_kind(status: int, message: str) -> ProviderErrorKind:
    if status == 429:
        return "rate_limit"
    if status >= 500:
        return "server"
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "not_found"
    if status == 408:
        return "timeout"
    if status in (400, 413, 422):
        lowered = message.lower()
        if any(marker in lowered for marker in _CONTEXT_MARKERS):
            return "context_length"
        return "bad_request"
    return "other"


def _retry_after_s(headers: Any) -> float | None:
    if headers is None:
        return None
    ms = headers.get("retry-after-ms")
    if ms:
        try:
            return max(0.0, float(ms) / 1000.0)
        except ValueError:
            pass
    value = headers.get("retry-after")
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            return None  # HTTP-date form: ignore, use backoff
    return None


def _error_message(exc: openai.APIStatusError) -> str:
    body = exc.body
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    return str(exc.message)


def map_openai_error(exc: Exception) -> ProviderError:
    """Translate SDK exceptions into `ProviderError`, scrubbing the message."""
    if isinstance(exc, openai.APIStatusError):
        message = scrub(_error_message(exc))[:500]
        return ProviderError(
            _status_kind(exc.status_code, message),
            message,
            status=exc.status_code,
            retry_after_s=_retry_after_s(exc.response.headers),
        )
    if isinstance(exc, openai.APITimeoutError):
        return ProviderError("timeout", "request timed out")
    if isinstance(exc, openai.APIConnectionError):
        return ProviderError("connection", "connection error")
    return ProviderError("other", scrub(f"{type(exc).__name__}: {exc}")[:500])


def response_headers(raw: Any) -> dict[str, str]:
    """Lower-cased response headers without the ones that must never be kept."""
    return {k.lower(): v for k, v in raw.items() if k.lower() not in _DROPPED_HEADERS}


def _int_header(headers: dict[str, str], name: str) -> int | None:
    value = headers.get(name)
    if value is None:
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def _extra(obj: Any, name: str) -> Any:
    value = getattr(obj, name, None)
    if value is None:
        extras = getattr(obj, "model_extra", None) or {}
        value = extras.get(name)
    return value


class BifrostProvider:
    """Self-hosted OpenAI-compatible gateway (vLLM) through the official openai SDK."""

    name = "bifrost"

    def __init__(
        self,
        api_base: str,
        api_key: str,
        *,
        timeout_s: float = 60.0,
        http_client: httpx2.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_base:
            raise ValueError("BIFROST_BASE_URL is not set")
        self._clock = clock
        self._client = openai.OpenAI(
            base_url=api_base,
            api_key=api_key or "not-set",
            timeout=timeout_s,
            max_retries=0,  # retries live in app.integrations.llm.retry
            http_client=http_client,
            default_headers=NO_GATEWAY_TOOLS_HEADERS,
        )

    def _kwargs(self, request: ChatRequest) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"model": request.model, "messages": request.messages}
        optional = {
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "response_format": request.response_format,
            "tools": request.tools,
            "tool_choice": request.tool_choice,
            "seed": request.seed,
            "top_logprobs": request.top_logprobs,
            "timeout": request.timeout_s,
        }
        kwargs.update({k: v for k, v in optional.items() if v is not None})
        if request.logprobs:
            kwargs["logprobs"] = True
        if request.extra_body:
            kwargs["extra_body"] = request.extra_body
            kwargs["extra_headers"] = {PASSTHROUGH_HEADER: "true"}
        return kwargs

    def chat(self, request: ChatRequest) -> ChatResponse:
        started = self._clock()
        try:
            raw = self._client.chat.completions.with_raw_response.create(**self._kwargs(request))
            completion = raw.parse()
        except openai.OpenAIError as exc:
            raise map_openai_error(exc) from None
        latency_ms = int((self._clock() - started) * 1000)
        headers = response_headers(raw.headers)
        if not completion.choices:
            raise ProviderError("other", "response had no choices")
        choice = completion.choices[0]
        message = choice.message
        tool_calls: list[ToolCall] = []
        for call in message.tool_calls or []:
            function = getattr(call, "function", None)
            if function is not None:
                tool_calls.append(
                    ToolCall(id=call.id, name=function.name, arguments=function.arguments or "")
                )
        logprobs: list[TokenLogprob] | None = None
        if choice.logprobs is not None and choice.logprobs.content:
            logprobs = [
                TokenLogprob(
                    token=item.token,
                    logprob=item.logprob,
                    top=[(t.token, t.logprob) for t in (item.top_logprobs or [])],
                )
                for item in choice.logprobs.content
            ]
        usage = completion.usage
        reasoning = _extra(message, "reasoning") or _extra(message, "reasoning_content")
        # Only the routed model name is kept. The routing-provider header names the operator's
        # upstream machine (seen: host labels and a private IP), so it is never read, stored,
        # logged or traced.
        resolved = headers.get(ROUTED_MODEL_HEADER) or completion.model or None
        return ChatResponse(
            content=message.content,
            tool_calls=tool_calls,
            finish_reason=choice.finish_reason,
            tokens_in=usage.prompt_tokens if usage else 0,
            tokens_out=usage.completion_tokens if usage else 0,
            model=completion.model,
            resolved_model=resolved,
            upstream_latency_ms=_int_header(headers, UPSTREAM_LATENCY_HEADER),
            latency_ms=latency_ms,
            headers=headers,
            logprobs=logprobs,
            reasoning=str(reasoning) if reasoning else None,
        )

    def chat_stream(self, request: ChatRequest) -> StreamResult:
        """Streaming chat with `stream_options.include_usage` (used by the probe for TTFT)."""
        kwargs = self._kwargs(request)
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
        started = self._clock()
        ttft: int | None = None
        parts: list[str] = []
        tokens_in: int | None = None
        tokens_out: int | None = None
        chunks = 0
        try:
            stream = self._client.chat.completions.create(**kwargs)
            for chunk in stream:
                chunks += 1
                if chunk.usage is not None:
                    tokens_in = chunk.usage.prompt_tokens
                    tokens_out = chunk.usage.completion_tokens
                for choice in chunk.choices:
                    delta = choice.delta
                    piece = delta.content or _extra(delta, "reasoning") or ""
                    if piece and ttft is None:
                        ttft = int((self._clock() - started) * 1000)
                    if delta.content:
                        parts.append(delta.content)
        except openai.OpenAIError as exc:
            raise map_openai_error(exc) from None
        return StreamResult(
            text="".join(parts),
            ttft_ms=ttft,
            total_ms=int((self._clock() - started) * 1000),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            chunks=chunks,
        )

    def list_models(self) -> list[dict[str, Any]]:
        """`GET /v1/models`, keeping server-specific fields such as vLLM's `max_model_len`."""
        try:
            page = self._client.models.list()
            return [model.model_dump() for model in page.data]
        except openai.OpenAIError as exc:
            raise map_openai_error(exc) from None
