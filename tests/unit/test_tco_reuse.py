"""TCO can reuse replay records of an identical configuration instead of paying twice."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals.tco import reused_records


def _write(path: Path, rows: list[dict[str, object]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_reuse_selects_keys_and_sums_latency(tmp_path: Path) -> None:
    a = _write(
        tmp_path / "a.jsonl",
        [
            {"key": "T-1", "latency_ms": 1000, "triage_source": "llm"},
            {"key": "T-9", "latency_ms": 5000, "triage_source": "llm"},
        ],
    )
    b = _write(tmp_path / "b.jsonl", [{"key": "T-2", "latency_ms": 3000, "triage_source": "llm"}])
    records, wall = reused_records([a, b], {"T-1", "T-2"})
    assert [r["key"] for r in records] == ["T-1", "T-2"]
    assert wall == 4.0


def test_reuse_refuses_incomplete_records(tmp_path: Path) -> None:
    a = _write(tmp_path / "a.jsonl", [{"key": "T-1", "latency_ms": 1}])
    with pytest.raises(RuntimeError, match="lacks 1"):
        reused_records([a], {"T-1", "T-2"})
