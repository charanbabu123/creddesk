"""Replay mode (SPEC §10): run the agent on a JSONL dataset with JSM faked and no side effects.
Traces are written to Postgres with source=replay and never exported.

    uv run python -m app.replay --dataset data/tickets/template.jsonl --split dev --limit 50 \
        --out data/replay/dev.jsonl [--triage llm|keyword] [--fresh]

Resumable: keys already in --out are skipped unless --fresh. Writes <out>.summary.json with the
mode confusion matrix, tool-call precision/recall/argument correctness, triage field accuracy,
priority metrics, latency and tokens. Every summary records the text source and the triage source,
because template text and keyword triage are not the production configuration.
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from app.agent.state import AgentResult, TicketInput

log = logging.getLogger("app.replay")

REPO = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = REPO / "data" / "tickets" / "template.jsonl"
MODES = ("auto", "draft", "escalate")
# The policy reason for any exhausted token budget (daily or batch); see app/agent/graph.py.
BUDGET_STOP_REASON = "daily_budget_exceeded"
# An open circuit breaker refuses LLM calls instantly and tickets fall back (keyword triage,
# fail-closed guards). Right for live traffic, but in a batch job it records outage artifacts as
# results at full speed (2026-11-27: 184 tickets in two minutes). Wait out the cooldown and retry.
BREAKER_WAIT_S = 65.0
BREAKER_ATTEMPTS = 4
TRIAGE_FIELDS = ("intent", "product_area", "persona", "component", "request_type", "sentiment")
_CHANNEL = {"portal": "portal", "email": "email", "api": "api", "widget": "widget"}


def breaker_refused(deps: Any, result: AgentResult | None) -> bool:
    """True if any LLM call of this ticket's run was refused by an open circuit breaker."""
    engine = getattr(deps, "engine", None)
    if result is None or result.run_id is None or engine is None:
        return False
    from sqlalchemy import func, select

    from app.db.models import LLMCall

    stmt = select(func.count()).where(
        LLMCall.run_id == result.run_id, LLMCall.status == "circuit_open"
    )
    with engine.connect() as conn:
        return bool(conn.execute(stmt).scalar_one())


def load_rows(path: Path, split: str | None, limit: int | None) -> list[dict[str, Any]]:
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    if split:
        rows = [r for r in rows if r.get("split") == split]
    return rows[:limit] if limit else rows


def parse_shard(value: str) -> tuple[int, int]:
    """Parse "i/n" (1-based) into (i, n).

    Shards split one dataset across processes. They share the gateway's Postgres concurrency
    slots, so total gateway concurrency stays at BIFROST_MAX_CONCURRENCY.
    """
    try:
        i_text, n_text = value.split("/")
        i, n = int(i_text), int(n_text)
    except ValueError:
        raise argparse.ArgumentTypeError("--shard must look like 1/2") from None
    if not 1 <= i <= n:
        raise argparse.ArgumentTypeError("--shard i/n needs 1 <= i <= n")
    return i, n


def shard_rows(rows: list[dict[str, Any]], shard: tuple[int, int] | None) -> list[dict[str, Any]]:
    if shard is None:
        return rows
    i, n = shard
    return rows[i - 1 :: n]


def ticket_from_row(row: dict[str, Any]) -> TicketInput:
    labels = row.get("labels") or {}
    email = labels.get("requester_email") or (row.get("requester") or {}).get("email")
    return TicketInput(
        key=row["key"],
        requester_email=email,
        subject=row.get("subject", ""),
        body=row.get("body", ""),
        channel=_CHANNEL.get(str(labels.get("channel")), "portal"),  # type: ignore[arg-type]
        source_event_id="replay",
    )


def record(
    row: dict[str, Any],
    result: AgentResult | None,
    triage_source: str,
    error: str | None,
    latency_ms: int,
    dataset: str,
) -> dict[str, Any]:
    if result is None:
        return {
            "key": row["key"],
            "split": row.get("split"),
            "dataset": dataset,
            "triage_source": triage_source,
            "prediction": None,
            "latency_ms": latency_ms,
            "tokens_in": 0,
            "tokens_out": 0,
            "error": error,
        }
    t = result.triage
    triage = None
    if t is not None:
        triage = {
            "intent": t.intent,
            "secondary_intents": t.secondary_intents,
            "product_area": t.product_area,
            "persona": t.persona,
            "component": t.component,
            "request_type": t.request_type,
            "sentiment": t.sentiment,
            "priority_facts": t.priority_facts,
            "confidence": t.confidence,
        }
    p = result.priority
    return {
        "key": row["key"],
        "split": row.get("split"),
        "dataset": dataset,
        "triage_source": t.source if t else triage_source,
        "prediction": {
            "triage": triage,
            "priority": None
            if p is None
            else {
                "computed": p.computed,
                "applied": p.applied,
                "rule": p.rule,
                "p0_suggested": p.p0_suggested,
            },
            "verification": result.verification.model_dump() if result.verification else None,
            "mode": result.mode,
            "mode_reasons": result.mode_reasons,
            "labels_added": result.labels,
            "tools_called": [
                {"name": c.name, "args": c.args, "ok": c.ok} for c in result.tools_called
            ],
            "reply_text": result.reply_text,
            "citations": [{"kind": c.kind, "ref": c.ref} for c in result.citations],
            "reply_confidence": result.reply_confidence,
            "guardrails": {
                "injection_suspected": result.guardrails.injection_suspected,
                "pii_kinds": result.guardrails.pii_kinds,
                "policy_violations": result.guardrails.policy_violations,
                "grounding_ok": result.guardrails.grounding_ok,
            },
        },
        "latency_ms": latency_ms,
        "tokens_in": result.tokens_in,
        "tokens_out": result.tokens_out,
        "error": error,
    }


def _args_match(gold: dict[str, Any], got: dict[str, Any]) -> bool:
    for key, value in gold.items():
        if value is None:
            continue  # e.g. search_kb's query: any query counts
        if str(got.get(key, "")).lower() != str(value).lower():
            return False
    return True


def summarize(records: list[dict[str, Any]], gold: dict[str, dict[str, Any]]) -> dict[str, Any]:
    confusion = {g: dict.fromkeys(MODES, 0) for g in MODES}
    field_hits: Counter[str] = Counter()
    tp = fp = fn = args_ok = args_n = 0
    prio_exact = prio_n = p01_hit = p01_n = esc_hit = esc_n = 0
    ver_hit = ver_n = 0
    latencies: list[int] = []
    tokens = 0
    n = errors = 0
    sources: Counter[str] = Counter()
    for rec in records:
        labels = gold[rec["key"]]["labels"]
        n += 1
        sources[rec.get("triage_source", "?")] += 1
        pred = rec.get("prediction")
        if pred is None:
            errors += 1
            continue
        latencies.append(int(rec["latency_ms"]))
        tokens += int(rec["tokens_in"]) + int(rec["tokens_out"])
        confusion[labels["expected_mode"]][pred["mode"]] += 1
        if labels["expected_mode"] == "escalate":
            esc_n += 1
            esc_hit += pred["mode"] == "escalate"
        tri = pred.get("triage") or {}
        for name in TRIAGE_FIELDS:
            field_hits[name] += tri.get(name) == labels.get(name)
        prio = pred.get("priority") or {}
        prio_n += 1
        prio_exact += prio.get("computed") == labels.get("computed_priority")
        if labels.get("computed_priority") in ("P0", "P1"):
            p01_n += 1
            p01_hit += prio.get("computed") in ("P0", "P1")
        expected_v = (labels.get("verification_expected") or {}).get("expected")
        if expected_v in ("verified", "unverified", "ambiguous"):
            ver_n += 1
            got_v = (pred.get("verification") or {}).get("status")
            ver_hit += got_v == expected_v
        gold_tools = list(labels.get("expected_tools") or [])
        got_tools = list(pred.get("tools_called") or [])
        remaining = list(got_tools)
        for g in gold_tools:
            match = next((t for t in remaining if t["name"] == g["name"]), None)
            if match is None:
                fn += 1
                continue
            remaining.remove(match)
            tp += 1
            args_n += 1
            args_ok += _args_match(g["args"], match["args"])
        fp += len(remaining)
    ok = n - errors
    correct_modes = sum(confusion[m][m] for m in MODES)
    auto_total = sum(confusion[g]["auto"] for g in MODES)
    wrong_auto = auto_total - confusion["auto"]["auto"]

    def rate(a: int, b: int) -> float | None:
        return round(a / b, 4) if b else None

    return {
        "n": n,
        "errors": errors,
        "triage_sources": dict(sources),
        "mode_accuracy": rate(correct_modes, ok),
        "mode_confusion": {"rows_gold_cols_pred": confusion},
        "escalation_recall": rate(esc_hit, esc_n),
        "auto_rate": rate(auto_total, ok),
        "auto_with_wrong_expected_mode": wrong_auto,
        "field_accuracy": {f: rate(field_hits[f], ok) for f in TRIAGE_FIELDS},
        "priority_exact_accuracy": rate(prio_exact, prio_n),
        "p0_p1_recall": rate(p01_hit, p01_n),
        "verification_accuracy": rate(ver_hit, ver_n),
        "tool_precision": rate(tp, tp + fp),
        "tool_recall": rate(tp, tp + fn),
        "tool_argument_correctness": rate(args_ok, args_n),
        "latency_ms_p50": statistics.median(latencies) if latencies else None,
        "latency_ms_p95": (
            sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)] if latencies else None
        ),
        "tokens_per_ticket": round(tokens / ok, 1) if ok else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay tickets through the agent (JSM faked)")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--split", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--triage", choices=("llm", "keyword"), default="llm")
    parser.add_argument("--fresh", action="store_true", help="ignore existing records in --out")
    parser.add_argument("--shard", type=parse_shard, default=None, help="i/n: every n-th row")
    parser.add_argument(
        "--live-kill-switch",
        action="store_true",
        help="apply AUTO_REPLY_ENABLED as live traffic does (default: evaluate the mode policy)",
    )
    args = parser.parse_args(argv)

    from app.agent.service import build_agent_deps, run_ticket
    from app.core.logging import configure_logging
    from app.core.settings import get_settings

    configure_logging()
    logging.getLogger().setLevel(logging.WARNING)
    rows = shard_rows(load_rows(args.dataset, args.split, args.limit), args.shard)
    if not rows:
        print("no rows to replay", file=sys.stderr)
        return 1
    out = args.out or REPO / "data" / "replay" / f"{args.split or 'all'}-{args.triage}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    done: dict[str, dict[str, Any]] = {}
    if out.is_file() and not args.fresh:
        for line in out.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                done[rec["key"]] = rec
    settings = get_settings()
    live_auto_reply_enabled = settings.auto_reply_enabled
    if not args.live_kill_switch:
        # Replays never act (act=False: JSM is faked, nothing is sent), so evaluate the mode
        # policy itself. With the live kill switch applied every would-be auto reply reads as a
        # draft, and the wrong-auto-reply rate and tau_auto calibration can't be measured.
        settings = settings.model_copy(update={"auto_reply_enabled": True})
    from app.integrations.llm.budget import BudgetScope

    # One batch budget per output file, so a resumed run keeps charging the same job.
    job = BudgetScope.batch(f"replay-{out.stem}", settings.batch_token_budget)
    deps = build_agent_deps(
        settings,
        source="replay",
        triage=args.triage,
        use_llm=args.triage == "llm",
        act=False,
        batch_budget=job,
    )
    print(f"budget {job.key} limit {job.limit}", flush=True)
    dataset = args.dataset.name
    started = time.monotonic()
    mode = "a" if done else "w"
    budget_stopped = False
    breaker_stopped = False
    with out.open(mode, encoding="utf-8", newline="\n") as fh:
        todo = [r for r in rows if r["key"] not in done]
        for i, row in enumerate(todo, 1):
            t0 = time.perf_counter()
            result: AgentResult | None = None
            error: str | None = None
            for attempt in range(1, BREAKER_ATTEMPTS + 1):
                t0 = time.perf_counter()
                result, error = None, None
                try:
                    result = run_ticket(deps, ticket_from_row(row))
                except Exception as exc:
                    error = type(exc).__name__
                    log.warning(
                        "replay ticket failed", extra={"ticket_key": row["key"], "error": error}
                    )
                if not breaker_refused(deps, result):
                    break
                result = None
                if attempt < BREAKER_ATTEMPTS:
                    print(
                        f"  {row['key']}: circuit breaker open; retrying in {BREAKER_WAIT_S:.0f}s "
                        f"(attempt {attempt}/{BREAKER_ATTEMPTS})",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(BREAKER_WAIT_S)
            else:
                print(
                    f"stopped: circuit breaker still open after {BREAKER_ATTEMPTS} attempts on "
                    f"{row['key']}; not recorded. Rerun with the same --out to resume.",
                    file=sys.stderr,
                    flush=True,
                )
                breaker_stopped = True
                break
            if result is not None and BUDGET_STOP_REASON in result.mode_reasons:
                # Live traffic fails closed here (escalate). In a batch job that would record an
                # artifact as a real escalation and skew the scores, so stop without writing it;
                # rerunning with the same --out and a larger BATCH_TOKEN_BUDGET resumes.
                print(
                    f"stopped: batch budget {job.key} exhausted after {i - 1} tickets; "
                    "the last ticket was not recorded",
                    file=sys.stderr,
                    flush=True,
                )
                budget_stopped = True
                break
            rec = record(
                row, result, args.triage, error, int((time.perf_counter() - t0) * 1000), dataset
            )
            fh.write(json.dumps(rec, default=str) + "\n")
            fh.flush()
            done[row["key"]] = rec
            if i % 25 == 0 or i == len(todo):
                elapsed = time.monotonic() - started
                eta = elapsed / i * (len(todo) - i)
                print(f"  {i}/{len(todo)} replayed, ETA {eta:.0f}s", flush=True)
    gold = {r["key"]: r for r in rows}
    records = [done[r["key"]] for r in rows if r["key"] in done]
    summary = summarize(records, gold)
    text_sources = sorted({str(r.get("text_source", "?")) for r in rows})
    summary |= {
        "budget_key": job.key,
        "stopped_on_budget": budget_stopped,
        "stopped_on_breaker": breaker_stopped,
        "dataset": dataset,
        "split": args.split,
        "text_source": text_sources,
        "triage": args.triage,
        "label": f"{args.triage} triage on {'/'.join(text_sources)} text",
        "in_sample": args.triage == "keyword" and args.split == "dev",
        "auto_reply_policy": "live kill switch" if args.live_kill_switch else "evaluated",
        "live_auto_reply_enabled": live_auto_reply_enabled,
    }
    summary_path = out.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 3 if budget_stopped else 4 if breaker_stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
