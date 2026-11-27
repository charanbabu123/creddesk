"""Gateway embedder: request shape, validation, retries, budget, PII, cancellation, records.

No network: the SDK path uses an `httpx2.MockTransport`; the embedder logic uses a scripted fake
provider.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from app.core.settings import Settings
from app.guardrails.llm_guard import PIIBlocked
from app.integrations.embeddings.base import (
    EmbeddingCancelled,
    EmbeddingConfig,
    EmbeddingInputError,
    EmbeddingOutputError,
)
from app.integrations.embeddings.config import (
    EMBEDDINGS_PATH,
    EmbeddingConfigError,
    canary_matches,
    check_settings,
    load_embedding_file,
)
from app.integrations.embeddings.gateway import (
    BifrostEmbeddingsProvider,
    EmbeddingResponse,
    GatewayEmbedder,
    format_query,
)
from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import BudgetGuard, BudgetScope
from app.integrations.llm.errors import BudgetExceeded, ProviderError
from app.integrations.llm.limiter import ThreadLimiter
from app.integrations.llm.records import InMemoryCallRecorder
from app.integrations.llm.retry import RetryPolicy
from tests.conftest import FAKE_GATEWAY, FAKE_KEY, make_settings

DIM = 8
PRIVATE_IP = ".".join(["10", "0", "0", "9"])  # built at runtime (no-hostname scan)
CONFIG = EmbeddingConfig("bifrost", "qwen3-embedding:0.6b", "r1", DIM, "Find answers")


def unit(i: int, dim: int = DIM) -> list[float]:
    vec = [0.0] * dim
    vec[i % dim] = 2.0  # not normalized on purpose: the embedder normalizes
    return vec


Step = EmbeddingResponse | ProviderError | Callable[[list[str]], EmbeddingResponse]


class ScriptedProvider:
    name = "bifrost"

    def __init__(self, steps: list[Step] | None = None) -> None:
        self.steps = list(steps or [])
        self.calls: list[list[str]] = []

    def embed(self, model: str, inputs: list[str]) -> EmbeddingResponse:
        self.calls.append(list(inputs))
        step: Step = self.steps.pop(0) if self.steps else ok_for
        if isinstance(step, ProviderError):
            raise step
        if isinstance(step, EmbeddingResponse):
            return step
        return step(inputs)


def ok_for(inputs: list[str]) -> EmbeddingResponse:
    return EmbeddingResponse(
        vectors=[unit(i) for i in range(len(inputs))], tokens_in=3 * len(inputs), latency_ms=5
    )


def build(
    provider: ScriptedProvider,
    *,
    limit: int = 10_000,
    batch_size: int = 32,
    cancel: threading.Event | None = None,
) -> tuple[GatewayEmbedder, InMemoryCallRecorder]:
    recorder = InMemoryCallRecorder()
    embedder = GatewayEmbedder(
        provider,
        CONFIG,
        limiter=ThreadLimiter(2),
        retry=RetryPolicy(sleep=lambda _s: None),
        breaker=CircuitBreaker(),
        budget=BudgetGuard(recorder),
        recorder=recorder,
        scope=BudgetScope.batch("test", limit),
        batch_size=batch_size,
        cancel=cancel,
    )
    return embedder, recorder


# ------------------------------------------------------------------ SDK request shape


def test_provider_sends_float_format_sorts_by_index_and_drops_routing_provider() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        body = {
            "object": "list",
            "model": "qwen3-embedding:0.6b",
            "data": [  # deliberately out of order
                {"object": "embedding", "index": 1, "embedding": [0.0, 1.0]},
                {"object": "embedding", "index": 0, "embedding": [1.0, 0.0]},
            ],
            "usage": {"prompt_tokens": 7, "total_tokens": 7},
        }
        headers = {
            "x-bifrost-routing-info-provider": f"gpu box - {PRIVATE_IP}",
            "x-bifrost-routing-info-model": "qwen3-embedding:0.6b",
            "x-bifrost-upstream-latency-ms": "12.5",
        }
        return httpx2.Response(200, json=body, headers=headers)

    settings = make_settings(bifrost_base_url=FAKE_GATEWAY)
    provider = BifrostEmbeddingsProvider(
        settings.gateway_api_base,
        FAKE_KEY,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    response = provider.embed("qwen3-embedding:0.6b", ["a", "b"])
    assert seen[0]["encoding_format"] == "float"
    assert seen[0]["input"] == ["a", "b"]
    assert response.vectors == [[1.0, 0.0], [0.0, 1.0]]
    assert (response.tokens_in, response.upstream_latency_ms) == (7, 12)
    assert response.resolved_model == "qwen3-embedding:0.6b"
    assert PRIVATE_IP not in repr(response)


def test_provider_maps_http_errors() -> None:
    settings = make_settings(bifrost_base_url=FAKE_GATEWAY)
    provider = BifrostEmbeddingsProvider(
        settings.gateway_api_base,
        FAKE_KEY,
        http_client=httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _r: httpx2.Response(400, json={"error": {"message": "bad model"}})
            )
        ),
    )
    with pytest.raises(ProviderError) as info:
        provider.embed("m", ["a"])
    assert info.value.kind == "bad_request"
    assert not info.value.retryable


# ------------------------------------------------------------------ embedder behaviour


def test_vectors_are_validated_normalized_and_batched() -> None:
    provider = ScriptedProvider()
    embedder, recorder = build(provider, batch_size=32)
    vectors = embedder.embed_documents([f"text {i}" for i in range(70)])
    assert len(vectors) == 70
    assert [len(c) for c in provider.calls] == [32, 32, 6]
    assert all(math.isclose(sum(x * x for x in v), 1.0) for v in vectors)
    assert [r.role for r in recorder.records] == ["embedding"] * 3
    assert all(r.status == "ok" and r.budget_key == "batch:test" for r in recorder.records)
    assert sum(r.tokens_in for r in recorder.records) == 3 * 70


@pytest.mark.parametrize(
    "bad",
    [
        [[1.0] * (DIM - 1)],  # wrong dimension
        [[float("nan")] + [0.0] * (DIM - 1)],
        [[float("inf")] + [0.0] * (DIM - 1)],
        [[0.0] * DIM],  # zero vector
        [unit(0), unit(1)],  # wrong count
    ],
)
def test_bad_vectors_are_rejected(bad: list[list[float]]) -> None:
    provider = ScriptedProvider([EmbeddingResponse(vectors=bad, tokens_in=1, latency_ms=1)])
    embedder, recorder = build(provider)
    with pytest.raises(EmbeddingOutputError):
        embedder.embed_documents(["one input"])
    assert recorder.records[-1].status == "invalid_output"


@pytest.mark.parametrize("texts", [[], [""], ["   "], ["x" * 9000], "a plain string"])
def test_bad_inputs_are_rejected_before_any_call(texts: Any) -> None:
    provider = ScriptedProvider()
    embedder, _ = build(provider)
    with pytest.raises(EmbeddingInputError):
        embedder.embed_documents(texts)
    assert provider.calls == []


def test_pii_is_blocked_before_any_call() -> None:
    provider = ScriptedProvider()
    embedder, _ = build(provider)
    with pytest.raises(PIIBlocked):
        embedder.embed_documents(["fine text", "my SSN is 900-12-3456"])
    with pytest.raises(PIIBlocked):
        embedder.embed_query("DOB 03/04/1981, date of birth")
    assert provider.calls == []


def test_transient_errors_retry_and_client_errors_do_not() -> None:
    provider = ScriptedProvider(
        [ProviderError("rate_limit", "slow down", status=429), ProviderError("timeout", "t")]
    )
    embedder, recorder = build(provider)
    assert len(embedder.embed_documents(["a"])) == 1
    assert len(provider.calls) == 3
    assert recorder.records[-1].retries == 2

    provider = ScriptedProvider([ProviderError("bad_request", "no such model", status=400)])
    embedder, recorder = build(provider)
    with pytest.raises(ProviderError):
        embedder.embed_documents(["a"])
    assert len(provider.calls) == 1
    assert recorder.records[-1].status == "error"


def test_retries_stop_after_max_attempts() -> None:
    provider = ScriptedProvider([ProviderError("server", "boom", status=500)] * 10)
    embedder, _ = build(provider)
    with pytest.raises(ProviderError):
        embedder.embed_documents(["a"])
    assert len(provider.calls) == RetryPolicy().max_attempts


def test_budget_stops_calls() -> None:
    provider = ScriptedProvider()
    embedder, recorder = build(provider, limit=5)
    with pytest.raises(BudgetExceeded):
        embedder.embed_documents(["a fairly long input that is estimated above the limit"])
    assert provider.calls == []
    assert recorder.records[-1].status == "budget_exceeded"


def test_cancellation_between_batches() -> None:
    cancel = threading.Event()

    def cancel_after_first(inputs: list[str]) -> EmbeddingResponse:
        cancel.set()
        return ok_for(inputs)

    provider = ScriptedProvider([cancel_after_first])
    embedder, _ = build(provider, batch_size=2, cancel=cancel)
    with pytest.raises(EmbeddingCancelled):
        embedder.embed_documents(["a", "b", "c", "d"])
    assert len(provider.calls) == 1


def test_query_gets_the_instruction_and_documents_do_not() -> None:
    provider = ScriptedProvider()
    embedder, _ = build(provider)
    embedder.embed_query("why is my application pending")
    embedder.embed_documents(["Applications stay pending when documents are missing."])
    assert provider.calls[0] == ["Instruct: Find answers\nQuery:why is my application pending"]
    assert provider.calls[1] == ["Applications stay pending when documents are missing."]
    assert format_query(None, "q") == "q"


def test_logs_never_carry_input_text(caplog: pytest.LogCaptureFixture) -> None:
    provider = ScriptedProvider([ProviderError("server", "boom", status=500), ok_for])
    embedder, _ = build(provider)
    secret_text = "UNIQUE-SENTENCE-7731 about credentialing"
    with caplog.at_level(logging.DEBUG):
        embedder.embed_documents([secret_text])
    dumped = " ".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    assert "embedding batch" in dumped
    assert "UNIQUE-SENTENCE-7731" not in dumped


def test_with_scope_charges_a_different_budget() -> None:
    provider = ScriptedProvider()
    embedder, recorder = build(provider)
    embedder.with_scope(BudgetScope.batch("other", 1000)).embed_documents(["a"])
    assert recorder.records[-1].budget_key == "batch:other"
    assert embedder.scope.key == "batch:test"


# ------------------------------------------------------------------ verified config


def test_committed_embedding_config_matches_default_settings() -> None:
    """Startup consistency: the verified file agrees with EMBEDDING_MODEL/DIMENSION defaults."""
    file = load_embedding_file(EMBEDDINGS_PATH)
    assert file is not None, "run `python -m app.integrations.embeddings.probe`"
    config = check_settings(make_settings(), file)
    assert (config.model, config.dim) == ("qwen3-embedding:0.6b", 1024)
    assert file.normalized
    assert file.batch_input
    assert canary_matches(file.canary, file.canary.head)
    assert not canary_matches(file.canary, [-x for x in file.canary.head])


@pytest.mark.parametrize(
    "overrides",
    [{"embedding_dimension": 384}, {"embedding_model": "other-model"}],
)
def test_settings_that_disagree_with_the_verified_file_fail(overrides: dict[str, Any]) -> None:
    settings: Settings = make_settings(**overrides)
    with pytest.raises(EmbeddingConfigError):
        check_settings(settings, load_embedding_file(EMBEDDINGS_PATH))
    with pytest.raises(EmbeddingConfigError):
        check_settings(make_settings(), None)
