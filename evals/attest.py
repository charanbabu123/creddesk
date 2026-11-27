"""Eval attestation for CI (SPEC §26): `uv run python -m evals.attest`.

Fails (exit 1) unless evals/reports/latest.json exists and records the current prompt hashes,
schema_version and graph_version, the active KB version (when the DB is reachable), passed every
gated metric with none left not_run, and is no older than --max-age-days. CI never calls the
gateway: this only compares a committed report with the committed code.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from evals.versions import REPO, UNKNOWN, current_versions

LATEST = REPO / "evals" / "reports" / "latest.json"


def problems(
    report: dict[str, Any] | None,
    current: dict[str, Any],
    *,
    db_checked: bool,
    max_age_days: int | None = None,
    now: datetime | None = None,
) -> tuple[list[str], list[str]]:
    """(problems, warnings). Any problem fails attestation."""
    if report is None:
        return ["evals/reports/latest.json is missing: run `uv run python -m evals.run`"], []
    out: list[str] = []
    warnings: list[str] = []
    recorded = report.get("versions") or {}

    rec_prompts: dict[str, str] = recorded.get("prompts") or {}
    cur_prompts: dict[str, str] = current.get("prompts") or {}
    for pid in sorted(set(rec_prompts) | set(cur_prompts)):
        if rec_prompts.get(pid) != cur_prompts.get(pid):
            out.append(f"prompt {pid} changed since the last eval report (re-run the evals)")
    if recorded.get("schema_version") != current.get("schema_version"):
        out.append(
            f"schema_version {current.get('schema_version')} != reported "
            f"{recorded.get('schema_version')}"
        )
    graph = current.get("graph_version")
    if graph in (None, UNKNOWN):
        out.append("GRAPH_VERSION could not be read from app/agent/graph.py")
    elif recorded.get("graph_version") != graph:
        out.append(f"graph_version {graph} != reported {recorded.get('graph_version')}")
    if db_checked:
        if recorded.get("kb_version") != current.get("kb_version"):
            out.append(
                f"kb_version {current.get('kb_version')} != reported {recorded.get('kb_version')}"
            )
    else:
        warnings.append(
            f"database unreachable: kb_version taken as recorded ({recorded.get('kb_version')})"
        )

    gates = report.get("gates") or []
    if not gates:
        out.append("the report has no gates")
    for gate in gates:
        if not gate.get("gated", True):
            continue
        if gate.get("status") == "not_run":
            out.append(f"gate {gate.get('metric')} was not run")
        elif gate.get("status") != "pass":
            out.append(
                f"gate {gate.get('metric')} failed: {gate.get('value')} {gate.get('op')} "
                f"{gate.get('gate')} required"
            )
    if (report.get("regression") or {}).get("status") == "fail":
        out.append("regression against evals/baseline.json")
    if not report.get("passed"):
        out.append("the report did not pass")

    if max_age_days is not None:
        try:
            generated = datetime.fromisoformat(str(report.get("generated_at")))
        except ValueError:
            out.append("the report has no valid generated_at")
        else:
            if (now or datetime.now(UTC)) - generated > timedelta(days=max_age_days):
                out.append(f"the report is older than {max_age_days} days")
    return out, warnings


def load(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the committed eval report is current")
    parser.add_argument("--report", type=Path, default=LATEST)
    parser.add_argument("--max-age-days", type=int, default=None)
    args = parser.parse_args(argv)

    engine = None
    try:
        from app.db.session import db_is_up, get_engine

        candidate = get_engine()
        engine = candidate if db_is_up(candidate) else None
    except Exception:
        engine = None
    current = current_versions(engine)
    db_checked = engine is not None and current.get("kb_version") is not None
    found, warnings = problems(
        load(args.report), current, db_checked=db_checked, max_age_days=args.max_age_days
    )
    for warning in warnings:
        print(f"warning: {warning}")
    if found:
        print("eval attestation FAILED:")
        for problem in found:
            print(f"  - {problem}")
        return 1
    print("eval attestation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
