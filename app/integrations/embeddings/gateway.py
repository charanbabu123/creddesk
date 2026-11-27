"""Gateway embeddings: `qwen3-embedding:0.6b` through the self-hosted OpenAI-compatible gateway
(ADR-007). Same safety rails as chat calls:

- the shared concurrency cap (`BIFROST_MAX_CONCURRENCY`, across API and workers), the circuit
  breaker, retries with jitter on 429/5xx/timeouts only (a 4xx fails at once), and the token budget
  ledger: each batch writes one `llm_calls` row (role `embedding`, tokens = reported prompt tokens);
- a PII tripwire on every input (CLAUDE.md rule 3), input limits, and output validation (count,
  dimension, finite values; vectors are L2-normalized);
- logs carry sizes and latency, never text. The routing-provider response header is dropped.

Doc refs (read 2026-11-26):
- openai-python `embeddings.create(input, model, encoding_format, dimensions)`. Without
  `encoding_format` the SDK asks for base64, so "float" is sent explicitly. `data` order isn't
  guaranteed: sort by `index`. https://github.com/openai/openai-python/blob/main/src/openai/resources/embeddings.py
- Qwen3-Embedding query format `Instruct: {task}\\nQuery:{query}` (no space after "Query:");
  documents get no instruction. https://huggingface.co/Qwen/Qwen3-Embedding-0.6B
"""

from __future__ import annotations

import copy
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import openai

from app.guardrails.llm_guard import PIIBlocked
from app.guardrails.redaction import PIIDetected, ensure_no_pii
from app.integrations.embeddings.base import (
    MAX_INPUT_CHARS,
    EmbeddingCancelled,
    EmbeddingConfig,
    EmbeddingOutputError,
    validate_inputs,
    validate_vectors,
)
from app.integrations.llm.breaker import CircuitBreaker
from app.integrations.llm.budget import CHARS_PER_TOKEN, BudgetGuard, BudgetScope
from app.integrations.llm.errors import BudgetExceeded, ProviderError
from app.integrations.llm.limiter import ConcurrencyLimiter
from app.integrations.llm.provider import (
    ROUTED_MODEL_HEADER,
    UPSTREAM_LATENCY_HEADER,
    map_openai_error,
    response_headers,
)
from app.integrations.llm.records import CallRecorder, CallStatus, LLMCallRecord
from app.integrations.llm.retry import RetryPolicy

if TYPE_CHECKING:
    import httpx2

log = logging.getLogger(__name__)

EMBEDDING_ROLE = "embedding"


@dataclass
class EmbeddingResponse:
    vectors: list[list[float]]
    tokens_in: int
    latency_ms: int
    upstream_latency_ms: int | None = None
    resolved_model: str | None = None


class EmbeddingsProvider(Protocol):
    name: str

    def embed(self, model: str, inputs: list[str]) -> EmbeddingResponse: ...


class BifrostEmbeddingsProvider:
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
            max_retries=0,  # retries live in GatewayEmbedder
            http_client=http_client,
        )

    def embed(self, model: str, inputs: list[str]) -> EmbeddingResponse:
        started = self._clock()
        try:
            raw = self._client.embeddings.with_raw_response.create(
                model=model, input=inputs, encoding_format="float"
            )
            parsed = raw.parse()
        except openai.OpenAIError as exc:
            raise map_openai_error(exc) from None
        latency_ms = int((self._clock() - started) * 1000)
        headers = response_headers(raw.headers)
        data = sorted(parsed.data, key=lambda item: item.index)
        upstream = headers.get(UPSTREAM_LATENCY_HEADER)
        try:
            upstream_ms = int(float(upstream)) if upstream is not None else None
        except ValueError:
            upstream_ms = None
        return EmbeddingResponse(
            vectors=[list(item.embedding) for item in data],
            tokens_in=parsed.usage.prompt_tokens if parsed.usage else 0,
            latency_ms=latency_ms,
            upstream_latency_ms=upstream_ms,
            resolved_model=headers.get(ROUTED_MODEL_HEADER) or parsed.model or None,
        )


def format_query(instruction: str | None, query: str) -> str:
    """Qwen3-Embedding query format; documents are embedded as-is."""
    if not instruction:
        return query
    return f"Instruct: {instruction}\nQuery:{query}"


class GatewayEmbedder:
    def __init__(
        self,
        provider: EmbeddingsProvider,
        config: EmbeddingConfig,
        *,
        limiter: ConcurrencyLimiter,
        retry: RetryPolicy,
        breaker: CircuitBreaker,
        budget: BudgetGuard,
        recorder: CallRecorder,
        scope: BudgetScope,
        batch_size: int = 32,
        max_input_chars: int = MAX_INPUT_CHARS,
        cancel: threading.Event | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        self._provider = provider
        self._config = config
        self._limiter = limiter
        self._retry = retry
        self._breaker = breaker
        self._budget = budget
        self._recorder = recorder
        self._scope = scope
        self._batch_size = batch_size
        self._max_chars = max_input_chars
        self.cancel = cancel or threading.Event()

    @property
    def dim(self) -> int:
        return self._config.dim

    @property
    def config(self) -> EmbeddingConfig:
        return self._config

    @property
    def scope(self) -> BudgetScope:
        return self._scope

    def with_scope(self, scope: BudgetScope) -> GatewayEmbedder:
        """The same embedder charging a different budget (e.g. one batch job)."""
        clone = copy.copy(self)
        clone._scope = scope
        return clone

    def _checked(self, texts: Sequence[str]) -> list[str]:
        items = validate_inputs(texts, max_chars=self._max_chars)
        try:
            ensure_no_pii(items)
        except PIIDetected as exc:
            raise PIIBlocked(exc.kinds) from None
        return items

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        items = self._checked(texts)
        vectors: list[list[float]] = []
        for start in range(0, len(items), self._batch_size):
            if self.cancel.is_set():
                raise EmbeddingCancelled(f"cancelled after {start} of {len(items)} inputs")
            vectors.extend(self._send(items[start : start + self._batch_size]))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        (item,) = self._checked([text])
        return self._send([format_query(self._config.query_instruction, item)])[0]

    def _send(self, batch: list[str]) -> list[list[float]]:
        estimate = math.ceil(sum(len(t) for t in batch) / CHARS_PER_TOKEN)
        attempt = 0
        latency_ms = 0
        while True:
            attempt += 1
            try:
                self._budget.check(self._scope, estimate)
            except BudgetExceeded:
                self._record("budget_exceeded", len(batch), attempt, latency_ms, None)
                raise
            self._breaker.before_call()
            try:
                with self._limiter.slot():
                    response = self._provider.embed(self._config.model, batch)
            except ProviderError as err:
                if err.retryable:
                    self._breaker.record_failure()
                else:
                    self._breaker.record_success()  # the gateway answered; it's up
                if self._retry.should_retry(attempt, err):
                    log.warning(
                        "embedding retry",
                        extra={"attempt": attempt, "error_kind": err.kind, "batch": len(batch)},
                    )
                    self._retry.sleep(self._retry.delay_for(attempt, err))
                    continue
                self._record("error", len(batch), attempt, latency_ms, None, error_kind=err.kind)
                raise
            except BaseException:
                self._breaker.release_trial()
                raise
            self._breaker.record_success()
            latency_ms += response.latency_ms
            try:
                vectors = validate_vectors(response.vectors, count=len(batch), dim=self.dim)
            except EmbeddingOutputError:
                self._record(
                    "invalid_output", len(batch), attempt, latency_ms, response, error_kind="output"
                )
                raise
            self._record("ok", len(batch), attempt, latency_ms, response, estimate=estimate)
            return vectors

    def _record(
        self,
        status: CallStatus,
        batch_size: int,
        attempt: int,
        latency_ms: int,
        response: EmbeddingResponse | None,
        *,
        error_kind: str | None = None,
        estimate: int = 0,
    ) -> None:
        tokens_in = 0
        if response is not None:
            # Charge what the gateway reports; fall back to the estimate if it reports nothing.
            tokens_in = response.tokens_in or estimate
        self._recorder.record(
            LLMCallRecord(
                role=EMBEDDING_ROLE,
                provider=self._provider.name,
                model=self._config.model,
                prompt_version=f"embed:{self._config.revision}",
                budget_key=self._scope.key,
                status=status,
                resolved_model=response.resolved_model if response else None,
                tokens_in=tokens_in,
                latency_ms=latency_ms,
                upstream_latency_ms=response.upstream_latency_ms if response else None,
                retries=max(attempt - 1, 0),
                error_kind=error_kind,
            )
        )
        log.info(
            "embedding batch",
            extra={
                "status": status,
                "batch": batch_size,
                "tokens_in": tokens_in,
                "latency_ms": latency_ms,
                "retries": max(attempt - 1, 0),
            },
        )
