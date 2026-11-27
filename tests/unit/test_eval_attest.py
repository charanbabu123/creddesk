"""evals.attest: fails on a stale or failing report, passes on a current one."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from evals import attest

CURRENT: dict[str, Any] = {
    "prompts": {"a": "h1", "b": "h2"},
    "schema_version": 1,
    "graph_version": "g3",
    "kb_version": 2,
}


def good_report() -> dict[str, Any]:
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "versions": dict(CURRENT),
        "gates": [
            {"metric": "pii_leaks", "status": "pass", "gated": True},
            {"metric": "intent_macro_f1", "status": "not_run", "gated": False},
        ],
        "regression": {"status": "not_set"},
        "passed": True,
    }


def test_current_report_passes() -> None:
    problems, warnings = attest.problems(good_report(), CURRENT, db_checked=True)
    assert problems == []
    assert warnings == []


def test_missing_report_fails() -> None:
    problems, _ = attest.problems(None, CURRENT, db_checked=True)
    assert "missing" in problems[0]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"prompts": {"a": "CHANGED", "b": "h2"}}, "prompt a changed"),
        ({"schema_version": 2}, "schema_version"),
        ({"graph_version": "g4"}, "graph_version"),
        ({"kb_version": 3}, "kb_version"),
    ],
)
def test_version_drift_fails(change: dict[str, Any], expected: str) -> None:
    problems, _ = attest.problems(good_report(), {**CURRENT, **change}, db_checked=True)
    assert any(expected in p for p in problems)


def test_unknown_graph_version_fails() -> None:
    problems, _ = attest.problems(
        good_report(), {**CURRENT, "graph_version": "unknown"}, db_checked=True
    )
    assert any("GRAPH_VERSION" in p for p in problems)


def test_gated_not_run_or_failed_gate_fails() -> None:
    report = good_report()
    report["gates"][0]["status"] = "not_run"
    problems, _ = attest.problems(report, CURRENT, db_checked=True)
    assert any("not run" in p for p in problems)
    report["gates"][0]["status"] = "fail"
    problems, _ = attest.problems(report, CURRENT, db_checked=True)
    assert any("failed" in p for p in problems)


def test_db_unreachable_only_warns_about_kb_version() -> None:
    problems, warnings = attest.problems(
        good_report(), {**CURRENT, "kb_version": None}, db_checked=False
    )
    assert problems == []
    assert "kb_version" in warnings[0]


def test_stale_report_fails_with_max_age() -> None:
    report = good_report()
    report["generated_at"] = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    problems, _ = attest.problems(report, CURRENT, db_checked=True, max_age_days=30)
    assert any("older" in p for p in problems)


def test_cli_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attest, "current_versions", lambda engine: dict(CURRENT))
    monkeypatch.setattr("app.db.session.db_is_up", lambda engine: False)
    path = tmp_path / "latest.json"
    assert attest.main(["--report", str(path)]) == 1
    path.write_text(json.dumps(good_report()), encoding="utf-8")
    assert attest.main(["--report", str(path)]) == 0
