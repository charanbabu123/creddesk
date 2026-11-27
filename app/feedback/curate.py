"""Curation queue (SPEC §16): a person reviews redacted feedback; approved items become dev eval
cases (evals/datasets/curated.jsonl) and the few-shot pool for `compose`
(evals/datasets/fewshot_pool.jsonl). Nothing is used for training or prompts without approval.

CLI: `uv run python -m app.feedback.curate list | approve <id> | reject <id>`
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select, update

from app.db.models import Draft, Feedback
from app.guardrails.redaction import ensure_no_pii

REPO_ROOT = Path(__file__).resolve().parents[2]
CURATED_PATH = REPO_ROOT / "evals" / "datasets" / "curated.jsonl"
FEWSHOT_PATH = REPO_ROOT / "evals" / "datasets" / "fewshot_pool.jsonl"


def pending(engine: Engine, limit: int = 50) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                Feedback.id,
                Feedback.ticket_key,
                Feedback.bucket,
                Feedback.label,
                Feedback.edit_ratio,
                Feedback.at,
            )
            .where(Feedback.curation_status == "pending")
            .order_by(Feedback.at)
            .limit(limit)
        ).all()
    return [
        {
            "id": r[0],
            "ticket_key": r[1],
            "bucket": r[2],
            "label": r[3],
            "edit_ratio": r[4],
            "at": r[5].isoformat(),
        }
        for r in rows
    ]


def _append(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def decide(
    engine: Engine,
    feedback_id: int,
    approve: bool,
    *,
    curated_path: Path = CURATED_PATH,
    fewshot_path: Path = FEWSHOT_PATH,
) -> dict[str, Any]:
    with engine.begin() as conn:
        row = conn.execute(
            select(
                Feedback.ticket_key,
                Feedback.final_body_redacted,
                Feedback.bucket,
                Feedback.label,
                Feedback.draft_id,
                Feedback.curation_status,
            )
            .where(Feedback.id == feedback_id)
            .with_for_update()
        ).first()
        if row is None:
            raise LookupError(f"feedback {feedback_id} not found")
        if row[5] != "pending":
            raise ValueError(f"feedback {feedback_id} is already {row[5]}")
        conn.execute(
            update(Feedback)
            .where(Feedback.id == feedback_id)
            .values(curation_status="approved" if approve else "rejected")
        )
        draft = None
        if row[4] is not None:
            draft = conn.execute(select(Draft.body).where(Draft.id == row[4])).scalar_one_or_none()
    result = {"id": feedback_id, "status": "approved" if approve else "rejected"}
    if not approve or not row[1]:
        return result
    ensure_no_pii([row[1], draft or ""])  # stored redacted; refuse anything that slipped through
    now = datetime.now(UTC).isoformat()
    _append(
        curated_path,
        {
            "key": row[0],
            "split": "dev",
            "source": "curated_feedback",
            "feedback_id": feedback_id,
            "ai_draft_redacted": draft,
            "final_reply_redacted": row[1],
            "bucket": row[2],
            "label": row[3],
            "approved_at": now,
        },
    )
    if row[3] != "ai-draft-bad":
        _append(
            fewshot_path,
            {
                "key": row[0],
                "reply_redacted": row[1],
                "feedback_id": feedback_id,
                "approved_at": now,
            },
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Review feedback for evals and few-shots")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("feedback_id", type=int)
    args = parser.parse_args(argv)

    from app.db.session import get_engine

    engine = get_engine()
    if args.cmd == "list":
        items = pending(engine)
        for item in items:
            print(json.dumps(item))
        print(f"{len(items)} pending")
        return 0
    print(json.dumps(decide(engine, args.feedback_id, args.cmd == "approve")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
