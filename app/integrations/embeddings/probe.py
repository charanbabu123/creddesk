"""Embedding probe: `uv run python -m app.integrations.embeddings.probe [--dry-run]`.

Two small requests with synthetic sentences: one single input and one batch of three (the canary
repeated first, to check batch support and ordering). It reports dimension, finite values, L2 norm,
usage and latency, then writes `config/embeddings.yaml`. It stops (exit 1, nothing written) when:
- the dimension differs from EMBEDDING_DIMENSION (the KB schema is built for that dimension),
- values are not finite, or the batch response is mis-sized or out of order,
- the canary no longer matches the stored one: the model changed under the same name, so the KB
  index must be rebuilt as a new generation; re-run with `--accept-new-revision` once planned.
Both calls are charged to a small batch budget and recorded in `llm_calls`.
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from app.core.logging import configure_logging
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import Settings, get_settings
from app.integrations.embeddings.config import (
    DEFAULT_QUERY_INSTRUCTION,
    EMBEDDINGS_PATH,
    Canary,
    EmbeddingFile,
    canary_matches,
    cosine,
    load_embedding_file,
)
from app.integrations.embeddings.gateway import BifrostEmbeddingsProvider, EmbeddingResponse
from app.integrations.llm.budget import BudgetGuard, BudgetScope
from app.integrations.llm.errors import LLMError
from app.integrations.llm.factory import build_llm_stack
from app.integrations.llm.records import InMemoryCallRecorder, LLMCallRecord, PgCallRecorder

PROBE_TOKEN_CAP = 2_000
CANARY_TEXT = "This is a test sentence to verify the embedding model."
BATCH_TEXTS = [
    CANARY_TEXT,
    "Applications may remain pending when required documents are missing.",
    "Reset your portal password from the sign-in page.",
]
CANARY_HEAD = 16


def _finite(vec: list[float]) -> bool:
    return all(math.isfinite(x) for x in vec)


def _norm(vec: list[float]) -> float:
    return math.sqrt(sum(x * x for x in vec))


def probe(settings: Settings, *, accept_new_revision: bool, write: bool, path: Path) -> int:
    stack = build_llm_stack(settings)
    ledger = stack.recorder
    if not isinstance(ledger, PgCallRecorder | InMemoryCallRecorder):  # pragma: no cover
        raise TypeError("recorder must also be a budget ledger")
    if not isinstance(ledger, PgCallRecorder):
        print("warning: database unreachable; calls are not recorded in llm_calls")
    scope = BudgetScope.batch(f"embed-probe-{datetime.now(UTC):%Y%m%dT%H%M%S}", PROBE_TOKEN_CAP)
    budget = BudgetGuard(ledger)
    provider = BifrostEmbeddingsProvider(
        settings.gateway_api_base,
        settings.bifrost_api_key.get_secret_value(),
        timeout_s=settings.bifrost_timeout_s,
    )
    model = settings.embedding_model

    def call(inputs: list[str]) -> EmbeddingResponse:
        budget.check(scope, sum(len(t) for t in inputs))
        with stack.transport.limiter.slot():
            try:
                response = provider.embed(model, inputs)
            except LLMError as err:
                ledger.record(
                    LLMCallRecord(
                        role="embedding_probe",
                        provider=provider.name,
                        model=model,
                        prompt_version="embed-probe@1",
                        budget_key=scope.key,
                        status="error",
                        error_kind=getattr(err, "kind", "other"),
                    )
                )
                raise
        ledger.record(
            LLMCallRecord(
                role="embedding_probe",
                provider=provider.name,
                model=model,
                prompt_version="embed-probe@1",
                budget_key=scope.key,
                status="ok",
                resolved_model=response.resolved_model,
                tokens_in=response.tokens_in,
                latency_ms=response.latency_ms,
                upstream_latency_ms=response.upstream_latency_ms,
            )
        )
        return response

    problems: list[str] = []
    try:
        single = call([CANARY_TEXT])
        batch = call(BATCH_TEXTS)
    except LLMError as err:
        print(f"FAILED: {type(err).__name__}: {err}")
        return 1

    vec = single.vectors[0] if single.vectors else []
    dim = len(vec)
    print(
        f"single: dim={dim} finite={_finite(vec)} l2_norm={_norm(vec):.6f} "
        f"tokens={single.tokens_in} latency_ms={single.latency_ms} "
        f"upstream_ms={single.upstream_latency_ms} model={single.resolved_model}"
    )
    batch_ok = len(batch.vectors) == len(BATCH_TEXTS)
    order_cos = cosine(vec, batch.vectors[0]) if batch_ok and dim else 0.0
    print(
        f"batch: items={len(batch.vectors)} canary_first_cosine={order_cos:.6f} "
        f"tokens={batch.tokens_in} latency_ms={batch.latency_ms}"
    )

    if dim != settings.embedding_dimension:
        problems.append(
            f"STOP: the gateway returned {dim} dimensions, EMBEDDING_DIMENSION is "
            f"{settings.embedding_dimension}. Not changing anything; decide before building the KB."
        )
    if not _finite(vec) or not all(_finite(v) for v in batch.vectors):
        problems.append("non-finite values in the response")
    if not batch_ok or order_cos < 0.999:
        problems.append("batch response is mis-sized or out of order")
    normalized = abs(_norm(vec) - 1.0) < 1e-3

    head = [round(x, 6) for x in vec[:CANARY_HEAD]]
    previous = load_embedding_file(path)
    revision = datetime.now(UTC).strftime("%Y-%m-%d")
    if previous is not None and previous.model == model:
        if canary_matches(previous.canary, head):
            revision = previous.revision
            print(f"canary matches revision {revision}")
        elif not accept_new_revision:
            problems.append(
                f"canary no longer matches revision {previous.revision}: the model behind "
                f"{model!r} changed. Rebuild the KB as a new index generation, then re-run with "
                "--accept-new-revision."
            )
        else:
            print(f"canary changed: new revision {revision} (rebuild the KB index generation)")

    if problems:
        for problem in problems:
            print(problem)
        print(f"budget {scope.key}; nothing written")
        return 1

    record = EmbeddingFile(
        probed_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        provider="bifrost",
        model=model,
        revision=revision,
        dimension=dim,
        normalized=normalized,
        batch_input=batch_ok,
        encoding_format="float",
        query_instruction=(previous.query_instruction if previous else DEFAULT_QUERY_INSTRUCTION),
        canary=Canary(text=CANARY_TEXT, head=head),
    )
    if write:
        _write(path, record)
        print(f"wrote {path.relative_to(path.parents[1])}")
    print(f"verified: {model} dim={dim} normalized={normalized}; budget {scope.key}")
    return 0


def _write(path: Path, record: EmbeddingFile) -> None:
    header = (
        "# Written by `uv run python -m app.integrations.embeddings.probe`. Re-run it when the\n"
        "# gateway or the embedding model changes. A changed canary means the model changed under\n"
        "# the same name: rebuild the KB as a new index generation (docs/RAG_OPERATIONS.md).\n"
    )
    data: dict[str, Any] = record.model_dump()
    path.write_text(
        header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify the gateway embedding model")
    parser.add_argument("--dry-run", action="store_true", help="probe but don't write the file")
    parser.add_argument("--accept-new-revision", action="store_true")
    args = parser.parse_args(argv)
    settings = get_settings()
    scrubber = build_scrubber_from_settings(settings)
    configure_scrubber(scrubber)
    configure_logging("WARNING", scrubber)
    if not settings.bifrost_base_url:
        print("BIFROST_BASE_URL is not set in .env", file=sys.stderr)
        return 2
    return probe(
        settings,
        accept_new_revision=args.accept_new_revision,
        write=not args.dry_run,
        path=EMBEDDINGS_PATH,
    )


if __name__ == "__main__":
    raise SystemExit(main())
