"""Replay as a batch job: its own batch budget, sharding, and stopping (not recording) when the
budget runs out, so budget artifacts never score as real escalations. No network, no DB."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

import app.agent.service as service_mod
import app.core.settings as settings_mod
from app import replay
from app.agent.state import AgentResult, GuardrailsOut
from app.integrations.llm.budget import BudgetScope
from tests.conftest import make_settings


def _rows(n: int) -> list[dict[str, Any]]:
    labels = {
        "expected_mode": "draft",
        "intent": "other",
        "computed_priority": "P3",
        "expected_tools": [],
    }
    return [
        {"key": f"T-{i}", "split": "dev", "subject": "s", "body": "b", "labels": labels}
        for i in range(n)
    ]


def _result(key: str, reasons: list[str]) -> AgentResult:
    return AgentResult(
        key=key,
        run_id=None,
        mode="escalate" if reasons else "draft",
        mode_reasons=reasons,
        reply_text="",
        citations=[],
        reply_confidence=None,
        triage=None,
        priority=None,
        verification=None,
        tools_called=[],
        labels=[],
        guardrails=GuardrailsOut(),
        actions=[],
    )


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    seen: dict[str, Any] = {"budgets": [], "keys": []}
    monkeypatch.setattr(
        settings_mod, "get_settings", lambda: make_settings(batch_token_budget=1234)
    )

    def fake_deps(settings: Any, **kwargs: Any) -> object:
        seen["budgets"].append(kwargs.get("batch_budget"))
        return object()

    def fake_run(deps: object, ticket: Any) -> AgentResult:
        seen["keys"].append(ticket.key)
        reasons = [replay.BUDGET_STOP_REASON] if ticket.key in seen.get("exhaust", ()) else []
        return _result(ticket.key, reasons)

    monkeypatch.setattr(service_mod, "build_agent_deps", fake_deps)
    monkeypatch.setattr(service_mod, "run_ticket", fake_run)
    dataset = tmp_path / "data.jsonl"
    dataset.write_text("".join(json.dumps(r) + "\n" for r in _rows(6)), encoding="utf-8")
    seen["dataset"] = dataset
    seen["out"] = tmp_path / "out.jsonl"
    return seen


def _main(w: dict[str, Any], *extra: str) -> int:
    return replay.main(
        ["--dataset", str(w["dataset"]), "--out", str(w["out"]), "--triage", "keyword", *extra]
    )


def _recorded(w: dict[str, Any]) -> list[str]:
    lines = w["out"].read_text(encoding="utf-8").splitlines()
    return [json.loads(x)["key"] for x in lines if x.strip()]


def test_replay_charges_its_own_batch_budget_not_the_daily_one(wired: dict[str, Any]) -> None:
    assert _main(wired) == 0
    (budget,) = wired["budgets"]
    assert isinstance(budget, BudgetScope)
    assert budget.key == "batch:replay-out"
    assert budget.limit == 1234


def test_budget_exhaustion_stops_without_recording_and_resumes(wired: dict[str, Any]) -> None:
    wired["exhaust"] = {"T-3"}
    assert _main(wired) == 3
    assert _recorded(wired) == ["T-0", "T-1", "T-2"]  # T-3 was an artifact: not written
    summary = json.loads(wired["out"].with_suffix(".summary.json").read_text(encoding="utf-8"))
    assert summary["stopped_on_budget"] is True
    assert summary["n"] == 3
    wired["exhaust"] = set()
    assert _main(wired) == 0  # same --out: resumes where it stopped
    assert _recorded(wired) == [f"T-{i}" for i in range(6)]


def test_shards_partition_the_rows(wired: dict[str, Any]) -> None:
    rows = _rows(7)
    parts = [replay.shard_rows(rows, (i, 3)) for i in (1, 2, 3)]
    keys = sorted(r["key"] for part in parts for r in part)
    assert keys == sorted(r["key"] for r in rows)
    assert all(not set(map(str, a)) & set(map(str, b)) for a in parts for b in parts if a is not b)
    assert replay.shard_rows(rows, None) == rows


@pytest.mark.parametrize("bad", ["0/2", "3/2", "x", "1-2"])
def test_bad_shard_values_are_rejected(bad: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        replay.parse_shard(bad)


def test_auto_replies_ship_off() -> None:
    """Draft-only until calibration demonstrates the wrong-auto-reply bound (2026-11-27: not)."""
    from app.core.settings import Settings

    assert Settings(_env_file=None).auto_reply_enabled is False  # type: ignore[call-arg]
