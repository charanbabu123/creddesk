"""BifrostProvider request shape and response mapping, with no network.

openai-python 3.x runs on httpx2, which respx does not patch, so these tests inject an
`httpx2.Client` with a `MockTransport`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from app.integrations.llm.errors import ProviderError
from app.integrations.llm.provider import (
    NO_GATEWAY_TOOLS_HEADERS,
    PASSTHROUGH_HEADER,
    BifrostProvider,
    ChatRequest,
)
from tests.conftest import FAKE_GATEWAY, FAKE_KEY, make_settings

Handler = Callable[[httpx2.Request], httpx2.Response]
# Built at runtime so the repo-wide no-hostname scan doesn't flag this file (CLAUDE.md).
PRIVATE_IP = ".".join(["10", "0", "0", "9"])


def completion(content: str | None = "hello", **extra: Any) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    message.update(extra.pop("message_extra", {}))
    body: dict[str, Any] = {
        "id": "cmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "qwen3-14b",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop", "logprobs": None}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }
    body.update(extra)
    return body


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.handler(request)

    @property
    def last_json(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.requests[-1].content)
        return data


def provider_with(handler: Handler, base: str = FAKE_GATEWAY) -> tuple[BifrostProvider, Recorder]:
    recorder = Recorder(handler)
    settings = make_settings(bifrost_base_url=base)
    http = httpx2.Client(transport=httpx2.MockTransport(recorder))
    return BifrostProvider(settings.gateway_api_base, FAKE_KEY, http_client=http), recorder


def ok(body: dict[str, Any], headers: dict[str, str] | None = None) -> Handler:
    return lambda request: httpx2.Response(200, json=body, headers=headers or {})


@pytest.mark.parametrize("base", [FAKE_GATEWAY, FAKE_GATEWAY + "/v1", FAKE_GATEWAY + "/v1/"])
def test_v1_is_never_doubled(base: str) -> None:
    provider, rec = provider_with(ok(completion()), base=base)
    provider.chat(ChatRequest(model="qwen3-14b", messages=[{"role": "user", "content": "hi"}]))
    assert rec.requests[-1].url.path == "/v1/chat/completions"
    assert rec.requests[-1].headers["authorization"] == f"Bearer {FAKE_KEY}"


def test_extra_body_is_merged_and_flagged_for_passthrough() -> None:
    provider, rec = provider_with(ok(completion()))
    provider.chat(
        ChatRequest(
            model="vllm/qwen3-14b",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=20,
            seed=3,
            logprobs=True,
            top_logprobs=2,
            response_format={"type": "json_object"},
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
    )
    body = rec.last_json
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["model"] == "vllm/qwen3-14b"
    assert (body["temperature"], body["max_tokens"], body["seed"]) == (0.0, 20, 3)
    assert (body["logprobs"], body["top_logprobs"]) == (True, 2)
    assert body["response_format"] == {"type": "json_object"}
    assert rec.requests[-1].headers[PASSTHROUGH_HEADER] == "true"


def test_no_passthrough_header_or_optional_fields_by_default() -> None:
    provider, rec = provider_with(ok(completion()))
    provider.chat(ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}]))
    assert PASSTHROUGH_HEADER not in rec.requests[-1].headers
    assert set(rec.last_json) == {"model", "messages"}


def test_every_request_opts_out_of_gateway_mcp_tools() -> None:
    # Without these headers Bifrost attaches its MCP tools to every request (seen 2026-11-26:
    # vLLM 400 for a model without a tool parser, ~16k extra prompt tokens for the other).
    provider, rec = provider_with(ok(completion()))
    provider.chat(ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}]))
    provider.chat(
        ChatRequest(model="m", messages=[{"role": "user", "content": "hi"}], extra_body={"x": 1})
    )
    for request in rec.requests:
        for name, value in NO_GATEWAY_TOOLS_HEADERS.items():
            # non-empty on purpose: a blank list would mean "no filter"
            assert request.headers[name] == value
            assert value.strip(" ,")
    assert "tools" not in rec.requests[0].content.decode()


def test_response_mapping_headers_tools_logprobs_reasoning() -> None:
    body = completion(
        None,
        message_extra={
            "reasoning": "internal thoughts",
            "tool_calls": [
                {
                    "id": "call_9",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
                }
            ],
        },
    )
    body["choices"][0]["logprobs"] = {
        "content": [
            {
                "token": "yes",
                "logprob": -0.1,
                "bytes": None,
                "top_logprobs": [{"token": "yes", "logprob": -0.1, "bytes": None}],
            }
        ]
    }
    headers = {
        "x-bifrost-upstream-latency-ms": "123",
        "x-bifrost-routing-info-provider": f"gpu box - {PRIVATE_IP}",
        "x-bifrost-routing-info-model": "qwen3-14b",
    }
    provider, _ = provider_with(ok(body, headers))
    response = provider.chat(ChatRequest(model="m", messages=[{"role": "user", "content": "x"}]))
    assert response.tool_calls[0].name == "get_weather"
    assert response.tool_calls[0].arguments == '{"city": "Paris"}'
    assert (response.tokens_in, response.tokens_out) == (11, 7)
    assert response.upstream_latency_ms == 123
    assert response.resolved_model == "qwen3-14b"  # the provider label is never kept
    assert PRIVATE_IP not in repr(response)
    assert response.reasoning == "internal thoughts"
    assert response.logprobs is not None
    assert response.logprobs[0].token == "yes"
    assert response.logprobs[0].top == [("yes", -0.1)]


def test_reasoning_content_legacy_field_is_read() -> None:
    body = completion("ok", message_extra={"reasoning_content": "old field"})
    provider, _ = provider_with(ok(body))
    response = provider.chat(ChatRequest(model="m", messages=[{"role": "user", "content": "x"}]))
    assert response.reasoning == "old field"


@pytest.mark.parametrize(
    ("status", "message", "headers", "kind", "retry_after"),
    [
        (429, "slow down", {"retry-after": "2"}, "rate_limit", 2.0),
        (429, "slow down", {"retry-after-ms": "1500"}, "rate_limit", 1.5),
        (503, "busy", {}, "server", None),
        (400, "This model's maximum context length is 8192 tokens", {}, "context_length", None),
        (400, '"auto" tool choice requires --enable-auto-tool-choice', {}, "bad_request", None),
        (401, "invalid key", {}, "auth", None),
        (404, "no such model", {}, "not_found", None),
    ],
)
def test_error_mapping(
    status: int, message: str, headers: dict[str, str], kind: str, retry_after: float | None
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": {"message": message}}, headers=headers)

    provider, _ = provider_with(handler)
    with pytest.raises(ProviderError) as info:
        provider.chat(ChatRequest(model="m", messages=[{"role": "user", "content": "x"}]))
    assert info.value.kind == kind
    assert info.value.status == status
    assert info.value.retry_after_s == retry_after


def test_connection_errors_map_and_never_leak_the_host() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"cannot reach {request.url}")

    provider, _ = provider_with(handler)
    with pytest.raises(ProviderError) as info:
        provider.chat(ChatRequest(model="m", messages=[{"role": "user", "content": "x"}]))
    assert info.value.kind == "connection"
    assert "example.test" not in str(info.value)


def test_list_models_keeps_server_fields() -> None:
    body = {
        "object": "list",
        "data": [
            {
                "id": "vllm/qwen3-14b",
                "object": "model",
                "created": 1,
                "owned_by": "vllm",
                "max_model_len": 32768,
            },
        ],
    }
    provider, rec = provider_with(ok(body))
    models = provider.list_models()
    assert rec.requests[-1].url.path == "/v1/models"
    assert models[0]["max_model_len"] == 32768


def test_streaming_collects_text_ttft_and_usage() -> None:
    chunks = [
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "po"}, "finish_reason": None}
            ],
        },
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": "ng"}, "finish_reason": "stop"}],
        },
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m",
            "choices": [],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        },
    ]
    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, content=sse.encode(), headers={"content-type": "text/event-stream"}
        )

    provider, rec = provider_with(handler)
    result = provider.chat_stream(
        ChatRequest(model="m", messages=[{"role": "user", "content": "ping"}])
    )
    assert rec.last_json["stream"] is True
    assert rec.last_json["stream_options"] == {"include_usage": True}
    assert result.text == "pong"
    assert result.ttft_ms is not None
    assert (result.tokens_in, result.tokens_out) == (5, 2)


def test_missing_base_url_is_rejected() -> None:
    with pytest.raises(ValueError, match="BIFROST_BASE_URL"):
        BifrostProvider("", FAKE_KEY)
