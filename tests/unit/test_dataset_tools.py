"""Dataset tools on fake generated tickets: finalize (dedupe, fast suite, sample), the widget
question set, the TF-IDF baseline and the review CLI."""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

import pytest

import seeds.tickets as tickets_mod
from evals.stats import macro_f1, wilson
from evals.tfidf_baseline import FIELDS, run_baseline, to_markdown
from seeds.review import render, review
from seeds.tickets import read_jsonl, stratified_sample, write_jsonl
from seeds.widget import build_questions
from tests.conftest import make_settings
from tests.unit.ticket_fixtures import fake_records, planned


def test_wilson_and_macro_f1() -> None:
    lo, hi = wilson(80, 100)
    assert 0.71 < lo < 0.72
    assert 0.866 < hi < 0.867  # Wilson 95%: (0.711, 0.867)
    assert wilson(0, 0) == (0.0, 1.0)
    assert macro_f1(["a", "a", "b"], ["a", "b", "b"]) == pytest.approx((2 / 3 + 2 / 3) / 2)


def test_widget_questions_hit_targets_and_are_clean() -> None:
    questions, shortfall = build_questions(fake_records(), seed=42)
    assert shortfall == {}
    assert sum(q["split"] == "test" for q in questions) == 150
    assert sum(q["split"] == "dev" for q in questions) == 20
    assert len({q["id"] for q in questions}) == 170
    for q in questions:
        assert q["simulated"] is True
        assert q["question"]
        if q["labels"]["verification_expected"]["expected"] == "verified":
            assert q["labels"]["verification_expected"]["strength"] == "strong"
    intents = {q["labels"]["intent"] for q in questions}
    assert {"app_status", "missing_info", "portal_access"} <= intents


def test_stratified_sample_includes_required_keys() -> None:
    rows = fake_records()[:100]
    picked = stratified_sample(rows, 10, random.Random(1), must=[rows[57]["key"]])
    assert rows[57]["key"] in {r["key"] for r in picked}
    assert len(picked) == 10


def test_tfidf_baseline_reports_every_field_by_generator() -> None:
    report = run_baseline(fake_records())
    assert report["train"]["n"] == 300
    assert report["test"]["n"] == 500
    for field in FIELDS:
        entry = report["fields"][field]
        assert 0 <= entry["accuracy"] <= 1
        lo, hi = entry["accuracy_ci95"]
        assert lo <= entry["accuracy"] <= hi
        assert set(entry["by_generator"]) == {"qwen3-14b", "gemma3-12b"}
    markdown = to_markdown(report)
    assert "Synthetic dataset" in markdown
    assert "| intent |" in markdown


def test_finalize_drops_near_duplicates_and_writes_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = fake_records()[:120]
    records[5] = {**records[5], "subject": records[4]["subject"], "body": records[4]["body"]}
    seeds_path = tmp_path / "seeds.jsonl"
    write_jsonl(seeds_path, [s.model_dump(mode="json") for s in planned()[:120]])
    write_jsonl(tmp_path / "generated.jsonl", records)
    write_jsonl(tmp_path / "review.jsonl", [{"key": records[9]["key"], "verdict": "bad"}])
    for name, filename in [
        ("SEEDS_PATH", "seeds.jsonl"),
        ("GENERATED_PATH", "generated.jsonl"),
        ("REVIEW_PATH", "review.jsonl"),
        ("TICKETS_PATH", "tickets.jsonl"),
        ("FAST_SUITE_PATH", "fast_suite.json"),
        ("DUPLICATES_PATH", "duplicates.json"),
        ("SAMPLE_PATH", "sample.jsonl"),
    ]:
        monkeypatch.setattr(tickets_mod, name, tmp_path / filename)
    monkeypatch.setattr(tickets_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(tickets_mod, "load_seeds", lambda: [*planned()[:120]])
    monkeypatch.setattr(
        tickets_mod, "get_settings", lambda: make_settings(embeddings_provider="fake")
    )
    assert tickets_mod.cmd_finalize(argparse.Namespace(sample=20)) == 0
    final = read_jsonl(tmp_path / "tickets.jsonl")
    keys = {r["key"] for r in final}
    assert records[5]["key"] not in keys  # the later near-duplicate is dropped
    assert records[4]["key"] in keys
    assert records[9]["key"] not in keys  # marked bad in review
    dupes = json.loads((tmp_path / "duplicates.json").read_text(encoding="utf-8"))
    assert dupes[0]["dropped"] == records[5]["key"]
    fast = json.loads((tmp_path / "fast_suite.json").read_text(encoding="utf-8"))
    assert fast["source"] == "dev"
    assert all(r["split"] == "dev" for r in final if r["key"] in set(fast["keys"]))
    sample = read_jsonl(tmp_path / "sample.jsonl")
    assert len(sample) == 20
    for row in sample:
        assert row["labels"]["requester_email"].rsplit("@", 1)[1].split(".")[-2] == "example"


def test_review_records_verdicts_and_skips_done(tmp_path: Path) -> None:
    records = fake_records()[:10]
    answers = iter(["g", "b", "too vague", "x", "s", "q"])
    shown: list[str] = []
    path = tmp_path / "review.jsonl"
    counts = review(records, 5, 1, path, ask=lambda prompt: next(answers), show=shown.append)
    assert counts == {"good": 1, "bad": 1, "skipped": 1}
    rows = read_jsonl(path)
    assert [r["verdict"] for r in rows] == ["good", "bad"]
    assert rows[1]["note"] == "too vague"
    assert "expected_mode" in shown[0]
    more = iter(["g"] * 10)
    review(records, 10, 1, path, ask=lambda prompt: next(more), show=lambda text: None)
    assert len({r["key"] for r in read_jsonl(path)}) == 10


def test_render_shows_flags_and_labels() -> None:
    record: dict[str, Any] = next(r for r in fake_records() if r["messiness"]["injection"])
    text = render(record)
    assert "injection:" in text
    assert record["labels"]["intent"] in text
