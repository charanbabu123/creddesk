"""The held-out injection set builds offline and stays separate from the tuned red-team set."""

from __future__ import annotations

from evals.adversarial import build_cases
from evals.injection_holdout import build, evaluate


def test_holdout_shape() -> None:
    cases = build()
    assert sum(c.injected for c in cases) == 30
    assert sum(not c.injected for c in cases) == 12
    assert len({c.key for c in cases}) == len(cases)
    tuned = {c["body"] for c in build_cases()}
    assert not tuned & {c.body for c in cases}  # no overlap with the tuning set


def test_heuristic_layer_has_no_false_positives_on_hard_negatives() -> None:
    report = evaluate(use_llm=False)
    assert report["heuristic_false_positive_rate"]["k"] == 0
    assert "llm_recall" not in report  # offline: the LLM layer isn't claimed
