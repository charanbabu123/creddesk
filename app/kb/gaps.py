"""KB-gap report (plan D9): `GET /reports/kb-gaps` (admin key) and
`uv run python -m app.kb.gaps` (writes data/kb/reports/kb-gaps-<time>.md|json).

Findings, each with a deterministic recommendation (the model never writes policy or articles):
- uncovered ticket topics: a `kb_topics` entry with no active, approved document;
- unanswered questions: live retrievals (widget, tickets, MCP) whose gate said abstain, grouped by
  redacted query; eval questions that missed their documents (latest dev/test eval reports);
- documents never retrieved by any logged query;
- quarantined, failed, superseded and removed documents, thin pages, and stale pages (not updated
  in over a year).
Query text in the report is the redacted text from `kb_query_log`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine, text

from app.kb.sources import REPO_ROOT

TOPICS_PATH = REPO_ROOT / "config" / "kb_topics.yaml"
TICKET_SEEDS = REPO_ROOT / "data" / "tickets" / "seeds.jsonl"
EVAL_REPORTS = REPO_ROOT / "evals" / "reports"
STALE_AFTER = timedelta(days=365)
LIVE_SOURCES = ("widget", "ticket", "mcp", "admin", "cli")


def _topic_ticket_counts() -> Counter[str]:
    counts: Counter[str] = Counter()
    if not TICKET_SEEDS.exists():
        return counts
    for line in TICKET_SEEDS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            labels = row.get("labels", row)
            counts.update(labels.get("kb_topics", []))
    return counts


def _latest_eval(split: str) -> dict[str, Any] | None:
    files = sorted(EVAL_REPORTS.glob(f"retrieval-{split}-*.json"))
    for path in reversed(files):
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        if data.get("modes", {}).get("hybrid"):
            data["_path"] = path.relative_to(REPO_ROOT).as_posix()
            return data
    return None


def build_gap_report(engine: Engine, *, days: int = 30) -> dict[str, Any]:
    now = datetime.now(UTC)
    with engine.connect() as conn:
        docs = (
            conn.execute(
                text(
                    """
                SELECT d.id, d.canonical_ref, d.title, d.status, d.status_reason, d.audience,
                       d.source_updated_at, d.quality, s.id AS source_id, s.approval_status,
                       s.active AS source_active, s.source_type
                FROM kb_documents d JOIN kb_sources s ON s.id = d.source_id
                """
                )
            )
            .mappings()
            .all()
        )
        retrieved = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT DISTINCT c.document_id FROM kb_query_log q, "
                    "jsonb_array_elements_text(q.top_chunk_ids) AS cid(id) "
                    "JOIN kb_chunks c ON c.id = cid.id"
                )
            )
        }
        unanswered = (
            conn.execute(
                text(
                    """
                SELECT query_redacted, source, count(*) AS n, max(top_similarity) AS best,
                       max(at) AS last_seen
                FROM kb_query_log
                WHERE gate_outcome IN ('abstain', 'conflict') AND source = ANY(:sources)
                  AND at > :since
                GROUP BY query_redacted, source
                ORDER BY n DESC, last_seen DESC
                LIMIT 50
                """
                ),
                {"sources": list(LIVE_SOURCES), "since": now - timedelta(days=days)},
            )
            .mappings()
            .all()
        )

    servable = [
        d for d in docs
        if d["approval_status"] == "approved" and d["source_active"]
        and d["source_type"] != "eval_fixture"
    ]  # fmt: skip
    active_refs = {d["canonical_ref"] for d in servable if d["status"] == "active"}
    topics = yaml.safe_load(TOPICS_PATH.read_text(encoding="utf-8"))["topics"]
    demand = _topic_ticket_counts()
    uncovered = [
        {
            "topic": topic,
            "tickets": demand.get(topic, 0),
            "mapped": refs,
            "recommendation": "Author or approve an external article for this topic, then map it "
            "in config/kb_topics.yaml.",
        }
        for topic, refs in topics.items()
        if not set(refs) & active_refs
    ]
    unmapped_topics = sorted(set(demand) - set(topics))
    lifecycle = [
        {
            "ref": d["canonical_ref"],
            "title": d["title"],
            "status": d["status"],
            "reason": d["status_reason"],
            "recommendation": {
                "quarantined": "Review the flagged content; fix or reject the source document.",
                "failed": "Check the page structure or content selector, then re-crawl.",
                "superseded": "No action: the newer version is served.",
                "removed": "No action unless the page should still exist.",
            }.get(d["status"], ""),
        }
        for d in servable
        if d["status"] != "active"
    ]
    thin = [
        {
            "ref": d["canonical_ref"],
            "title": d["title"],
            "words": (d["quality"] or {}).get("words"),
            "recommendation": "Mostly a video or teaser: add a text summary of the steps.",
        }
        for d in servable
        if d["status"] == "active" and (d["quality"] or {}).get("thin")
    ]
    stale = [
        {"ref": d["canonical_ref"], "title": d["title"],
         "updated": d["source_updated_at"].date().isoformat(),
         "recommendation": "Confirm the content is still accurate, then bump its version."}
        for d in servable
        if d["status"] == "active" and d["source_updated_at"] is not None
        and now - d["source_updated_at"] > STALE_AFTER
    ]  # fmt: skip
    never = [
        {
            "ref": d["canonical_ref"],
            "title": d["title"],
            "recommendation": "Never retrieved: check whether it is findable (title, headings) or "
            "still needed.",
        }
        for d in servable
        if d["status"] == "active" and d["id"] not in retrieved
    ]
    eval_misses: list[dict[str, Any]] = []
    for split in ("dev", "test"):
        report = _latest_eval(split)
        if report is None:
            continue
        for q in report["modes"]["hybrid"]["questions"]:
            scores = q.get("scores")
            if (scores and scores["recall@5"] < 1.0) or not q["gate_ok"]:
                eval_misses.append(
                    {
                        "id": q["id"],
                        "split": split,
                        "category": q["category"],
                        "recall@5": scores["recall@5"] if scores else None,
                        "gate": q["gate"],
                        "expected_gate": q["expected_gate"],
                        "report": report["_path"],
                        "recommendation": "Improve the article's headings and wording for this "
                        "question, or add the missing document.",
                    }
                )
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "window_days": days,
        "counts": {
            "documents_servable": len(servable),
            "active": len(active_refs),
            "uncovered_topics": len(uncovered),
            "unanswered_live_queries": len(unanswered),
            "eval_misses": len(eval_misses),
            "lifecycle_issues": len(lifecycle),
            "thin": len(thin),
            "stale": len(stale),
            "never_retrieved": len(never),
        },
        "uncovered_topics": sorted(uncovered, key=lambda u: -u["tickets"]),
        "unmapped_ticket_topics": unmapped_topics,
        "unanswered_queries": [
            {
                "query": u["query_redacted"],
                "source": u["source"],
                "count": u["n"],
                "best_similarity": None if u["best"] is None else round(float(u["best"]), 3),
                "last_seen": u["last_seen"].isoformat(timespec="seconds"),
                "recommendation": "If this keeps coming up, write an article that answers it.",
            }
            for u in unanswered
        ],
        "eval_misses": eval_misses,
        "lifecycle_issues": lifecycle,
        "thin_documents": thin,
        "stale_documents": stale,
        "never_retrieved": never,
        "notes": [
            "Ticket topic demand comes from the synthetic ticket seeds (labeled simulated).",
            "Recommendations are rule-based; new policy text is never generated automatically.",
        ],
    }


def to_markdown(report: dict[str, Any]) -> str:
    c = report["counts"]
    lines = [
        "# KB gap report",
        "",
        f"Generated {report['generated_at']} (live-query window: {report['window_days']} days).",
        "",
        "| finding | count |",
        "|---|---|",
        *[f"| {k.replace('_', ' ')} | {v} |" for k, v in c.items()],
    ]
    sections = [
        ("Uncovered ticket topics", "uncovered_topics", ("topic", "tickets")),
        ("Unanswered live questions", "unanswered_queries", ("query", "source", "count")),
        (
            "Eval questions with misses",
            "eval_misses",
            ("id", "split", "category", "recall@5", "gate", "expected_gate"),
        ),
        ("Lifecycle issues", "lifecycle_issues", ("ref", "status", "reason")),
        ("Thin documents", "thin_documents", ("ref", "words")),
        ("Stale documents", "stale_documents", ("ref", "updated")),
        ("Never retrieved", "never_retrieved", ("ref", "title")),
    ]
    for title, key, cols in sections:
        rows = report.get(key) or []
        lines += ["", f"## {title} ({len(rows)})", ""]
        if not rows:
            lines.append("None.")
            continue
        lines += ["| " + " | ".join(cols) + " | recommendation |", "|" + "---|" * (len(cols) + 1)]
        for row in rows[:40]:
            cells = [str(row.get(col, "")) for col in cols]
            lines.append("| " + " | ".join(cells) + f" | {row.get('recommendation', '')} |")
    if report.get("unmapped_ticket_topics"):
        lines += [
            "",
            "Ticket topics missing from config/kb_topics.yaml: "
            + ", ".join(report["unmapped_ticket_topics"]),
        ]
    lines += ["", *[f"- {n}" for n in report["notes"]]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    from app.core.settings import get_settings
    from app.db.session import db_is_up, get_engine

    parser = argparse.ArgumentParser(description="KB gap report")
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)
    engine = get_engine(get_settings().database_url)
    if not db_is_up(engine):
        print("Postgres is not reachable", file=sys.stderr)
        return 2
    report = build_gap_report(engine, days=args.days)
    out = REPO_ROOT / "data" / "kb" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    path: Path = out / f"kb-gaps-{stamp}.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    path.with_suffix(".md").write_text(to_markdown(report), encoding="utf-8")
    print(to_markdown(report))
    print(f"report: {path.relative_to(REPO_ROOT).as_posix()} (+ .md)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
