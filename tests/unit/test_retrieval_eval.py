"""Retrieval-eval scoring: relevance rule, metrics, dataset integrity and the held-out guard."""

from __future__ import annotations

from collections import Counter
from datetime import date

import pytest

from app.kb.retriever import Hit
from evals.retrieval import DATASET, Question, is_relevant, load_questions, main, score


def hit(ref: str, text: str = "", header: str = "Doc") -> Hit:
    return Hit(
        chunk_id=ref, document_id=ref, source_id="s", source_type="authored_markdown",
        trust_level="synthetic", title="T", ref=ref, heading_path=["T"], section_title=None,
        context_header=header, text=text, audience="external", doc_version=1, updated_at=None,
        effective_date=date(2026, 1, 1), tokens=10,
    )  # fmt: skip


Q = Question(
    id="x", split="dev", category="simple", difficulty="easy", role="practitioner",
    query="q", answerable=True, expect_abstain=False, expected_route="kb",
    expected_docs=["kb_authored/a.md", "https://kb.example.test/page"],
    gold_spans=["Each file can be up to 10 MB"],
)  # fmt: skip


def test_relevance_rule() -> None:
    assert is_relevant(hit("kb_authored/a.md", "each file can be  up to 10 mb."), Q)
    assert not is_relevant(hit("kb_authored/a.md", "unrelated part of the same doc"), Q)
    assert is_relevant(hit("https://kb.example.test/page", "anything"), Q)  # doc-level for public
    assert not is_relevant(hit("kb_authored/other.md", "Each file can be up to 10 MB"), Q)


def test_metrics() -> None:
    hits = [
        hit("kb_authored/other.md"),
        hit("kb_authored/a.md", "Each file can be up to 10 MB"),
        hit("https://kb.example.test/page"),
    ]
    s = score(hits, Q)
    assert s["success@1"] == 0.0
    assert s["success@5"] == 1.0
    assert s["recall@5"] == 1.0
    assert s["recall@1"] == 0.0
    assert s["mrr"] == pytest.approx(0.5)
    assert s["precision@5"] == pytest.approx(2 / 5)
    assert 0.0 < s["ndcg@10"] < 1.0


def test_dataset_integrity() -> None:
    questions = load_questions(DATASET)
    assert len(questions) == 40
    assert Counter(q.split for q in questions) == {"dev": 20, "test": 20}
    assert len({q.id for q in questions}) == 40
    for q in questions:
        if q.answerable:
            assert q.expected_docs, q.id
        else:
            assert q.expect_abstain or q.expected_route != "kb", q.id
    by_split = {s: Counter(q.category for q in questions if q.split == s) for s in ("dev", "test")}
    assert by_split["dev"] == by_split["test"]  # same category mix in both splits


def test_test_split_needs_final_flag() -> None:
    assert main(["--split", "test"]) == 2
    assert main(["--split", "test", "--final", "--grid"]) == 2
