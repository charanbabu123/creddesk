"""Discovery pipeline (SPEC §8): JSONL and CSV input, HDBSCAN with KMeans fallback, LLM naming on
redacted samples only, opportunity scoring and the three outputs."""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from app.guardrails.llm_guard import PIIGuardProvider
from app.guardrails.redaction import ensure_no_pii
from app.integrations.embeddings.base import FakeEmbedder
from app.integrations.llm.fake import reply
from app.integrations.llm.provider import ChatRequest, ChatResponse
from discovery.run import (
    Item,
    items_from_csv,
    items_from_jsonl,
    load_assumptions,
    load_config,
    run_discovery,
    write_outputs,
)
from tests.unit.llm_helpers import BIG_BUDGET, harness
from tests.unit.ticket_fixtures import fake_records

TOPICS = ["password", "roster", "missing", "status"]


class KeywordEmbedder:
    """Puts texts that share a topic keyword close together (a stand-in for real embeddings)."""

    dim = 8

    def _vector(self, text: str) -> list[float]:
        topic = next((i for i, word in enumerate(TOPICS) if word in text.lower()), len(TOPICS))
        digest = hashlib.sha256(text.encode()).digest()
        vector = [(b - 127.5) / 2000 for b in digest[: self.dim]]
        vector[topic] += 1.0
        return vector

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


def topic_items(per_topic: int = 15) -> list[Item]:
    return [
        Item(id=f"T-{topic}-{i}", text=f"My {topic} question number {i} about the portal")
        for topic in TOPICS
        for i in range(per_topic)
    ]


def write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_jsonl_run_falls_back_to_kmeans_and_writes_outputs(tmp_path: Path) -> None:
    source = tmp_path / "tickets.jsonl"
    write_jsonl(source, fake_records()[:200])
    items = items_from_jsonl(source, load_config())
    result = run_discovery(
        items, FakeEmbedder(), load_config(), load_assumptions(), synthetic=True, source="x"
    )
    assert result.method == "kmeans"  # random vectors: HDBSCAN finds no structure
    write_outputs(result, tmp_path)
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "**Synthetic data.**" in report
    assert "distribution (intent mix" in report
    assert "assumptions, not measurements" in report
    rows = list(csv.DictReader((tmp_path / "opportunity.csv").open(encoding="utf-8")))
    dashboard = json.loads((tmp_path / "dashboard.json").read_text(encoding="utf-8"))
    assert len(rows) == len(dashboard["clusters"]) == len(result.clusters)
    assert dashboard["synthetic"] is True
    assert sum(c["volume"] for c in dashboard["clusters"]) + dashboard["unclustered"] == 200
    opportunities = [float(r["opportunity_minutes"]) for r in rows]
    assert opportunities == sorted(opportunities, reverse=True)


def test_hdbscan_finds_topic_clusters_and_scores_them() -> None:
    items = topic_items()
    result = run_discovery(
        items, KeywordEmbedder(), load_config(), load_assumptions(), synthetic=True, source="x"
    )
    assert result.method == "hdbscan"
    assert len(result.clusters) == 4
    for cluster in result.clusters:
        texts = {items[i].text.split()[1] for i in cluster.members}
        assert len(texts) == 1  # each cluster is one topic
        m = cluster.metrics
        expected = m["volume"] * m["handle_minutes_assumption"] * m["automatability_assumption"]
        assert m["opportunity_minutes"] == pytest.approx(expected, abs=0.6)


def test_csv_input_uses_the_column_map(tmp_path: Path) -> None:
    path = tmp_path / "export.csv"
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Issue key", "Summary", "Description", "Created"])
        for i, item in enumerate(topic_items(6)):
            writer.writerow([f"SUP-{i}", item.text, "SSN 900-12-3456 for reference", "2026-11-01"])
    items = items_from_csv(path, load_config())
    assert len(items) == 24
    assert all("900-12-3456" not in i.text for i in items)  # redacted at load
    result = run_discovery(
        items, KeywordEmbedder(), load_config(), load_assumptions(), synthetic=False, source="e"
    )
    write_outputs(result, tmp_path)
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "ticket export" in report
    assert "Synthetic data" not in report


def test_csv_with_missing_columns_is_explained(tmp_path: Path) -> None:
    path = tmp_path / "bad.csv"
    path.write_text("Key,Title\nA,b\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing columns"):
        items_from_csv(path, load_config())


def test_llm_naming_sees_only_redacted_samples(tmp_path: Path) -> None:
    secrets = ["900-12-3456", "03/14/1979", "Maria Lopez"]
    items = [
        Item(
            id=item.id,
            text=item.text
            + " ".join(["", "my SSN is 900-12-3456, DOB 03/14/1979, patient Maria Lopez"]),
        )
        for item in topic_items()
    ]
    # Loading redacts; simulate that step the way items_from_jsonl does.
    from app.guardrails.redaction import redact_text

    items = [Item(id=i.id, text=redact_text(i.text)) for i in items]

    def namer(request: ChatRequest) -> ChatResponse:
        payload = {
            "title": "Password reset problems",
            "description": "People can't sign in.",
            "category": "account_access",
        }
        return reply(json.dumps(payload))

    h = harness(default=namer)
    h.client.transport.provider = PIIGuardProvider(h.provider)
    result = run_discovery(
        items,
        KeywordEmbedder(),
        load_config(),
        load_assumptions(),
        synthetic=True,
        source="x",
        client=h.client,
        budget=BIG_BUDGET,
    )
    assert h.provider.calls == len(result.clusters) == 4
    for request in h.provider.requests:
        ensure_no_pii(request.messages)
        blob = json.dumps(request.messages)
        assert not any(secret in blob for secret in secrets)
    assert all(c.named_by.startswith("llm:") for c in result.clusters)
    assert {c.category for c in result.clusters} == {"account_access"}


def test_categories_match_the_assumptions() -> None:
    config = load_config()
    assumptions = load_assumptions()
    categories = set(config["categories"])
    for table in ("handle_minutes", "kb_coverage", "lookup_feasibility", "low_risk"):
        assert set(assumptions[table]) == categories, table
    assert set(config["category_keywords"]) <= categories
