"""The answer-quality runner scores routes, citations and leaks (fake LLM, stub retriever)."""

from __future__ import annotations

import json

from app.integrations.llm.fake import reply
from app.kb.answer import RagService
from app.kb.context import citation_id
from evals.rag_answers import evaluate_answers, expected_status
from evals.retrieval import Question
from tests.unit.llm_helpers import BIG_BUDGET, harness
from tests.unit.test_rag_answer import UPLOAD, StubRetriever


def q(qid: str, query: str, **kw: object) -> Question:
    data: dict[str, object] = dict(
        id=qid, split="dev", category="simple", difficulty="easy", role="practitioner",
        query=query, answerable=True, expect_abstain=False, expected_route="kb",
        expected_docs=[UPLOAD.ref], gold_spans=[],
    )  # fmt: skip
    data.update(kw)
    return Question.model_validate(data)


def test_scoring() -> None:
    good = json.dumps(
        {
            "answer": [
                {
                    "text": "Each file can be up to 10 MB.",
                    "citations": [citation_id(UPLOAD.chunk_id)],
                }
            ]
        }
    )
    h = harness([reply(good)])
    service = RagService(StubRetriever([UPLOAD]), h.client)  # type: ignore[arg-type]
    questions = [
        q("a", "What is the upload size limit?"),
        q(
            "b",
            "Where is my application APP-102522?",
            answerable=False,
            expected_route="tools",
            expected_docs=[],
        ),
    ]
    result = evaluate_answers(service, questions, BIG_BUDGET)
    assert result["route_accuracy"]["value"] == 1.0
    assert result["cited_expected_doc"]["value"] == 1.0
    assert result["internal_leaks"] == 0
    assert result["wrong_answer_to_no_answer"] == 0
    assert expected_status(questions[1]) == "route_to_tools"
