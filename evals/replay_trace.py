"""Print one run's trace from Postgres (SPEC §22): `uv run python -m evals.replay_trace <run_id>`.
Production and eval runs share the schema (agent_runs, run_spans, llm_calls). Attributes are
already redacted when stored; nothing here reaches the gateway or Langfuse."""

from __future__ import annotations

import argparse
import json
import uuid
from typing import Any

from sqlalchemy import Engine, text


def load_trace(engine: Engine, run_id: uuid.UUID) -> dict[str, Any] | None:
    with engine.connect() as conn:
        run = (
            conn.execute(
                text(
                    "SELECT id, ticket_key, trace_id, source, graph_version, started_at, "
                    "finished_at, mode, outcome, tokens_in, tokens_out "
                    "FROM agent_runs WHERE id = :id"
                ),
                {"id": run_id},
            )
            .mappings()
            .first()
        )
        if run is None:
            return None
        spans = (
            conn.execute(
                text(
                    "SELECT id, parent_id, name, kind, attributes_redacted, started_at, ended_at "
                    "FROM run_spans WHERE run_id = :id ORDER BY started_at, id"
                ),
                {"id": run_id},
            )
            .mappings()
            .all()
        )
        calls = (
            conn.execute(
                text(
                    "SELECT role, model, prompt_version, structured_mode, tool_mode, tokens_in, "
                    "tokens_out, latency_ms, retries, status FROM llm_calls WHERE run_id = :id "
                    "ORDER BY at"
                ),
                {"id": run_id},
            )
            .mappings()
            .all()
        )
    return {
        "run": dict(run),
        "spans": [dict(s) for s in spans],
        "llm_calls": [dict(c) for c in calls],
    }


def render(trace: dict[str, Any]) -> str:
    run = trace["run"]
    lines = [
        f"run {run['id']} ticket={run['ticket_key']} source={run['source']} "
        f"graph={run['graph_version']} mode={run['mode']} outcome={run['outcome']} "
        f"tokens={run['tokens_in']}+{run['tokens_out']}"
    ]
    children: dict[Any, list[dict[str, Any]]] = {}
    for span in trace["spans"]:
        children.setdefault(span["parent_id"], []).append(span)

    def walk(parent: Any, depth: int) -> None:
        for span in children.get(parent, []):
            ms = ""
            if span["started_at"] and span["ended_at"]:
                ms = f" {int((span['ended_at'] - span['started_at']).total_seconds() * 1000)}ms"
            attrs = json.dumps(span["attributes_redacted"] or {}, default=str)[:160]
            lines.append(f"{'  ' * (depth + 1)}{span['kind']}:{span['name']}{ms} {attrs}")
            walk(span["id"], depth + 1)

    walk(None, 0)
    for call in trace["llm_calls"]:
        lines.append(
            f"  llm {call['role']} {call['model']} {call['prompt_version']} "
            f"{call['structured_mode'] or call['tool_mode']} {call['tokens_in']}+"
            f"{call['tokens_out']} {call['latency_ms']}ms {call['status']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print a run trace from Postgres")
    parser.add_argument("run_id", type=uuid.UUID)
    args = parser.parse_args(argv)
    from app.db.session import get_engine

    trace = load_trace(get_engine(), args.run_id)
    if trace is None:
        print(f"no run {args.run_id}")
        return 1
    print(render(trace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
