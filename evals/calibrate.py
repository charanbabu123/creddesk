"""τ_auto calibration (SPEC §13, Phase 5): `uv run python -m evals.calibrate --replay <dev.jsonl>`.

Input: replay records from the **dev** split, produced with auto-reply eligibility decided by every
check except the confidence threshold (τ_auto = 0), so each auto record carries its
`reply_confidence`. For each τ on a grid, the records with confidence >= τ stay auto; the rest
would become drafts. Wrong auto-replies use evals.metrics.is_wrong_auto.

Choice: the lowest τ whose Wilson 95% **upper** bound on the wrong-auto-reply rate is <= 2%
("demonstrated"). If no τ demonstrates it, the recommendation is draft-only (no auto-replies);
the lowest τ whose point estimate is <= 2% is reported as an undemonstrated candidate. The test
split is refused: tuning on test would leak into the final evaluation.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evals import metrics as m
from evals.stats import wilson
from evals.versions import REPO

OUT = REPO / "evals" / "reports" / "calibration.json"
APPLY_PATH = REPO / "config" / "calibration.yaml"  # read by app/agent/policies.py
TARGET = 0.02
GRID = [round(0.50 + 0.01 * i, 2) for i in range(50)]


class TestSplitRefused(ValueError):
    pass


def curve(pairs: Sequence[m.Pair], grid: Sequence[float] = GRID) -> list[dict[str, Any]]:
    eligible = [p for p in pairs if p.mode == "auto"]
    total = len(pairs)
    points: list[dict[str, Any]] = []
    for tau in grid:
        autos = [p for p in eligible if float(p.pred.get("reply_confidence") or 0.0) >= tau]
        wrong = sum(m.is_wrong_auto(p) for p in autos)
        lo, hi = wilson(wrong, len(autos))
        correct = len(autos) - wrong
        points.append(
            {
                "tau": tau,
                "n_auto": len(autos),
                "wrong": wrong,
                "wrong_rate": round(wrong / len(autos), 4) if autos else None,
                "wrong_ci95": [round(lo, 4), round(hi, 4)] if autos else None,
                "automation_rate": round(correct / total, 4) if total else None,
            }
        )
    return points


def choose(points: Sequence[dict[str, Any]], target: float = TARGET) -> dict[str, Any]:
    demonstrated = [p for p in points if p["n_auto"] and p["wrong_ci95"][1] <= target]
    candidate = [p for p in points if p["n_auto"] and p["wrong_rate"] <= target]
    if demonstrated:
        best = demonstrated[0]
        return {
            "tau_auto": best["tau"],
            "demonstrated": True,
            "recommendation": f"τ_auto = {best['tau']}: Wilson upper bound "
            f"{best['wrong_ci95'][1]} <= {target} on n = {best['n_auto']} dev auto-replies",
        }
    return {
        "tau_auto": None,
        "demonstrated": False,
        "point_estimate_candidate": candidate[0]["tau"] if candidate else None,
        "recommendation": "draft-only: no τ keeps the Wilson 95% upper bound of the "
        f"wrong-auto-reply rate <= {target} on this dev sample; keep auto replies off "
        "(AUTO_REPLY_ENABLED=false or τ_auto = 1.0) until more dev data demonstrates it",
    }


def calibrate(records: Sequence[dict[str, Any]], gold: dict[str, dict[str, Any]]) -> dict[str, Any]:
    splits = {str(gold.get(str(r.get("key")), {}).get("split") or r.get("split")) for r in records}
    if "test" in splits or any(r.get("split") == "test" for r in records):
        raise TestSplitRefused("calibration uses the dev split only; test records were given")
    pairs, missing = m.pair_records(records, gold.values())
    points = curve(pairs)
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "split": "dev",
        "n_records": len(pairs),
        "n_auto_eligible": sum(p.mode == "auto" for p in pairs),
        "unmatched": missing[:20],
        "target_wrong_auto_rate": TARGET,
        "triage_source": m.counter(r.get("triage_source") for r in records),
        "curve": points,
        **choose(points),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tune τ_auto on dev replay records")
    parser.add_argument("--replay", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write config/calibration.yaml (only when the 2%% target is demonstrated)",
    )
    args = parser.parse_args(argv)
    from evals.run import load_gold, read_jsonl

    try:
        report = calibrate(read_jsonl(args.replay), load_gold())
    except TestSplitRefused as exc:
        print(str(exc))
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(report["recommendation"])
    if args.apply:
        if not apply(report):
            print("not applied: the target was not demonstrated; config/calibration.yaml unchanged")
            return 1
        print(f"applied τ_auto = {report['tau_auto']} to config/calibration.yaml")
    return 0


def apply(report: dict[str, Any], path: Path = APPLY_PATH) -> bool:
    """Write the tuned τ_auto for the mode policy; refuses an undemonstrated value."""
    if not report.get("demonstrated") or report.get("tau_auto") is None:
        return False
    lines = [
        "# Written by `uv run python -m evals.calibrate --apply` (SPEC §13). Tuned on dev only.",
        f"tau_auto: {report['tau_auto']}",
        "demonstrated: true",
        f"generated_at: '{report['generated_at']}'",
        f"n_records: {report['n_records']}",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return True


if __name__ == "__main__":
    raise SystemExit(main())
