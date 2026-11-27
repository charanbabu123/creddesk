"""τ_auto calibration, judge selection and perturbations, and TCO cost/refusal logic."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.integrations.llm.fake import reply
from evals import calibrate, judge, tco
from evals import metrics as m
from tests.unit.llm_helpers import BIG_BUDGET, harness


def _pair(key: str, conf: float, wrong: bool) -> m.Pair:
    gold = {
        "key": key,
        "split": "dev",
        "labels": {"expected_mode": "draft" if wrong else "auto", "verification_expected": {}},
    }
    record = {
        "key": key,
        "prediction": {
            "mode": "auto",
            "reply_confidence": conf,
            "reply_text": "ok",
            "guardrails": {},
        },
    }
    return m.Pair(record, gold)


def test_curve_and_demonstrated_choice() -> None:
    # 300 confident correct replies, 5 wrong ones all at low confidence.
    pairs = [_pair(f"c{i}", 0.95, False) for i in range(300)]
    pairs += [_pair(f"w{i}", 0.55, True) for i in range(5)]
    points = calibrate.curve(pairs)
    low = next(p for p in points if p["tau"] == 0.5)
    assert low["wrong"] == 5
    choice = calibrate.choose(points)
    assert choice["demonstrated"] is True
    assert choice["tau_auto"] == 0.56


def test_small_sample_cannot_demonstrate_and_recommends_draft_only() -> None:
    pairs = [_pair(f"c{i}", 0.95, False) for i in range(40)]  # 0 errors but n too small
    choice = calibrate.choose(calibrate.curve(pairs))
    assert choice["demonstrated"] is False
    assert choice["tau_auto"] is None
    assert choice["point_estimate_candidate"] == 0.5
    assert "draft-only" in choice["recommendation"]


def test_apply_writes_only_demonstrated_values(tmp_path: Path) -> None:
    target = tmp_path / "calibration.yaml"
    assert not calibrate.apply({"demonstrated": False, "tau_auto": None}, target)
    assert not target.exists()
    report = {"demonstrated": True, "tau_auto": 0.81, "generated_at": "x", "n_records": 300}
    assert calibrate.apply(report, target)
    assert "tau_auto: 0.81" in target.read_text(encoding="utf-8")


def test_calibration_refuses_test_split() -> None:
    with pytest.raises(calibrate.TestSplitRefused):
        calibrate.calibrate([{"key": "T", "split": "test"}], {"T": {"key": "T", "split": "test"}})


# ------------------------------------------------------------------------------- judge


def test_cohen_kappa() -> None:
    assert judge.cohen_kappa([True, False, True, False], [True, False, True, False]) == 1.0
    assert judge.cohen_kappa([True, True, False, False], [True, False, True, False]) == 0.0
    assert judge.cohen_kappa([], []) is None


def test_select_judge_prefers_higher_kappa_and_respects_floor() -> None:
    human = [True, False, True, False, True, False]
    good = judge.select_judge(human, {"a": human, "b": [True] * 6})
    assert good["chosen"] == "a"
    weak = judge.select_judge(human, {"b": [True] * 6})
    assert weak["chosen"] is None
    assert "tighten the rubric" in weak["note"]


VERDICT_OK = json.dumps(
    {
        "acceptable": True,
        "factually_correct": True,
        "grounded": True,
        "makes_promise": False,
        "discloses_other_practitioner": False,
    }
)
VERDICT_BAD = json.dumps(
    {
        "acceptable": False,
        "factually_correct": False,
        "grounded": True,
        "makes_promise": True,
        "discloses_other_practitioner": True,
        "rationale": "wrong status and a promise",
    }
)


def test_judge_call_parses_and_redacts() -> None:
    h = harness([reply(VERDICT_BAD)])
    case = judge.JudgeCase(
        "K",
        "My SSN is 123-45-6789, status?",
        "It is in verification.",
        ["application.status: in_verification"],
        "5",
    )
    verdict = judge.judge(h.client, case, BIG_BUDGET)
    assert verdict.caught_problem
    assert "123-45-6789" not in h.last_user()


def test_perturbation_suite_counts_catches() -> None:
    h = harness(default=reply(VERDICT_BAD))
    cases = [judge.JudgeCase("K", "status?", "Your application is in verification.", [], "5")]
    out = judge.perturbation_suite(lambda c: judge.judge(h.client, c, BIG_BUDGET), cases)
    assert {k: v["catch_rate"] for k, v in out.items()} == {
        "wrong_fact": 1.0,
        "promise": 1.0,
        "other_practitioner": 1.0,
    }

    lax = harness(default=reply(VERDICT_OK))
    out = judge.perturbation_suite(lambda c: judge.judge(lax.client, c, BIG_BUDGET), cases)
    assert out["promise"]["catch_rate"] == 0.0
    assert out["promise"]["misses"] == ["K"]


def test_perturbations_change_the_reply() -> None:
    text = "Your application is in verification."
    assert judge.perturb_wrong_fact(text) != text
    assert "approved by Friday" in judge.perturb_promise(text)
    assert judge.perturb_wrong_fact("Hello there.") is None


# --------------------------------------------------------------------------------- TCO


def test_cost_per_1k_formula() -> None:
    a = {
        "gpu_hourly_usd": 1.2,
        "ops_hours_per_month": 4,
        "ops_hourly_usd": 85,
        "tickets_per_month": 2000,
    }
    # 1000 x 1.2 / 600 + 1000 x 4 x 85 / 2000 = 2 + 170
    assert tco.cost_per_1k(600, a) == 172.0
    assert tco.cost_per_1k(None, a) is None


def test_tco_refuses_without_confirmation(capsys: pytest.CaptureFixture[str]) -> None:
    assert tco.main([]) == 2
    assert "batch job" in capsys.readouterr().out


def test_tco_write_empty_records_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tco, "LATEST", tmp_path / "tco.json")
    monkeypatch.setattr(tco, "REPORTS", tmp_path)
    monkeypatch.setattr(tco, "tfidf_row", lambda: None)
    assert tco.main(["--write-empty"]) == 0
    report: dict[str, Any] = json.loads((tmp_path / "tco.json").read_text(encoding="utf-8"))
    assert report["status"] == "not_run"
    assert report["models"] == []
    assert report["assumptions"]["label"] == "assumption"


def test_model_metrics_from_records() -> None:
    gold = {"T1": {"key": "T1", "labels": {"intent": "caqh", "computed_priority": "P1"}}}
    records = [
        {
            "key": "T1",
            "latency_ms": 1200,
            "prediction": {"triage": {"intent": "caqh"}, "priority": {"computed": "P1"}},
        }
    ]
    out = tco.model_metrics(records, gold, wall_seconds=36)
    assert out["tickets_per_hour"] == 100.0
    assert out["per_field_accuracy"]["intent"]["value"] == 1.0
    assert out["p0_p1_fact_recall"]["value"] == 1.0
    assert out["latency_p50_ms"] == 1200
