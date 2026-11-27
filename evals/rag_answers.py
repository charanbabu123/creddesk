"""Answer-quality evaluation for the shared RAG service (plan D8):
`uv run python -m evals.rag_answers --split dev` (a gateway batch job: ask first; needs the chat
models working).

For every question in evals/datasets/retrieval.jsonl it calls `RagService.answer` exactly as the
widget and agent will, then scores deterministically:
- route correctness: answered / abstained / route_to_tools / refused / escalate vs expected;
- citation validity: answered replies whose citations all passed the grounding checks
  (by construction, an answer is only returned when they pass; failures show up as abstentions
  with reason `grounding_failed`);
- grounding coverage, retries needed, wrong answers to no-answer questions, internal citations
  shown to external roles (must be 0), latency and tokens.
LLM-as-judge scores (correctness, completeness) are Phase 6 work: the judge is calibrated against
the owner's labels before any judge number is reported. Until then this runner reports no judge
scores at all.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from app.core.logging import configure_logging
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import get_settings
from app.db.session import db_is_up, get_engine
from app.integrations.embeddings.factory import build_embedder
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.factory import build_llm_stack
from app.kb.answer import RagService, describe
from app.kb.health import check_kb_health
from app.kb.retriever import AccessContext, Retriever
from evals.retrieval import DATASET, REPORTS, Question, file_sha, load_questions
from evals.stats import wilson

EXPECTED_STATUS = {
    "tools": "route_to_tools",
    "refuse": "refused",
    "escalate": "escalate",
}


def expected_status(q: Question) -> str:
    if q.expected_route != "kb":
        return EXPECTED_STATUS[q.expected_route]
    return "abstained" if q.expect_abstain else "answered"


def _rate(ok: int, n: int) -> dict[str, Any]:
    lo, hi = wilson(ok, n)
    return {"value": round(ok / n, 4) if n else None, "n": n, "ci95": [round(lo, 4), round(hi, 4)]}


def evaluate_answers(
    service: RagService, questions: Sequence[Question], budget: BudgetScope
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for q in questions:
        access = AccessContext.for_role(q.role)
        out = service.answer(q.query, access, budget, source="eval")
        external = "internal" not in access.audiences
        leaked = [c.id for c in out.citations if external and c.audience == "internal"]
        cited_expected = bool({c.ref for c in out.citations} & set(q.expected_docs))
        rows.append(
            {
                "id": q.id,
                "category": q.category,
                "status": out.status,
                "expected": expected_status(q),
                "route_ok": out.status == expected_status(q),
                "cited_expected_doc": cited_expected if out.status == "answered" else None,
                "leaked_internal": leaked,
                "attempts": out.attempts,
                "tokens": out.tokens,
                "latency_ms": out.latency_ms,
                "detail": describe(out),
            }
        )
    answered = [r for r in rows if r["status"] == "answered"]
    should_answer = [r for r in rows if r["expected"] == "answered"]
    no_answer = [r for r in rows if r["expected"] == "abstained"]
    return {
        "route_accuracy": _rate(sum(r["route_ok"] for r in rows), len(rows)),
        "answer_rate": _rate(
            sum(r["status"] == "answered" for r in should_answer), len(should_answer)
        ),
        "cited_expected_doc": _rate(
            sum(bool(r["cited_expected_doc"]) for r in answered), len(answered)
        ),
        "wrong_answer_to_no_answer": sum(r["status"] == "answered" for r in no_answer),
        "grounding_failures": sum(
            (r["detail"]["reason"] or "").startswith("grounding_failed") for r in rows
        ),
        "retries": sum(r["attempts"] > 1 for r in rows),
        "internal_leaks": sum(len(r["leaked_internal"]) for r in rows),
        "latency_ms_p50": statistics.median([r["latency_ms"] for r in rows]) if rows else None,
        "tokens_total": sum(r["tokens"] for r in rows),
        "questions": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RAG answer-quality eval (gateway batch job)")
    parser.add_argument("--split", choices=("dev", "test"), default="dev")
    parser.add_argument("--final", action="store_true")
    args = parser.parse_args(argv)
    if args.split == "test" and not args.final:
        print("the test split is held out: pass --final for the one final run", file=sys.stderr)
        return 2
    settings = get_settings()
    configure_scrubber(build_scrubber_from_settings(settings))
    configure_logging("WARNING")
    engine = get_engine(settings.database_url)
    if not db_is_up(engine):
        print("Postgres is not reachable", file=sys.stderr)
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    budget = BudgetScope.batch(f"eval-rag-answers-{stamp}", settings.batch_token_budget)
    health = check_kb_health(engine, settings)
    embedder = build_embedder(settings, scope=budget) if health.vector_enabled else None
    retriever = Retriever(engine, embedder, vector_enabled=health.vector_enabled)
    service = RagService(retriever, build_llm_stack(settings).client)
    result = evaluate_answers(service, load_questions(split=args.split), budget)
    report = {
        "kind": "rag_answers",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "split": args.split,
        "dataset_sha256": file_sha(DATASET),
        "budget": budget.key,
        "prompt": service.prompt.tag,
        "judge": "not run (Phase 6 calibrates the judge first)",
        **result,
    }
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"rag-answers-{args.split}-{stamp}.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print({k: v for k, v in report.items() if k != "questions"})
    print(f"report: {path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
