"""Widget question set (SPEC §7.4) for the deflection simulation (labeled simulated).

First messages come from the generator's `widget_message` on how-to and status tickets
(widget-eligible intents, English, no PII, no injection, verified requesters). 150 questions are
drawn from the test split and 20 from dev (the fast suite), stratified by intent. A widget session
is a strong identity factor (SPEC §14), so verify intents expect strong verification.

CLI: `uv run python -m seeds.widget` reads `data/tickets/tickets.jsonl` and writes
`data/widget/questions.jsonl`.
"""

from __future__ import annotations

import argparse
import random
from collections import Counter
from pathlib import Path
from typing import Any

from seeds.credentialing import REPO_ROOT
from seeds.tickets import TICKETS_PATH, read_jsonl, stratified_sample, write_jsonl

OUT_PATH = REPO_ROOT / "data" / "widget" / "questions.jsonl"
TARGETS = {"test": 150, "dev": 20}
VERIFY_INTENTS = frozenset({"app_status", "missing_info", "payer_participation", "recredentialing"})


def widget_question(ticket: dict[str, Any], number: int) -> dict[str, Any]:
    labels = ticket["labels"]
    requester = ticket["requester"]
    intents = [labels["intent"], *labels["secondary_intents"]]
    verification = dict(labels["verification_expected"])
    if verification["expected"] == "verified":
        verification["strength"] = "strong"
    return {
        "id": f"W-{number:03d}",
        "ticket_key": ticket["key"],
        "split": ticket["split"],
        "simulated": True,
        "question": ticket["widget_message"],
        "user_ref": {
            "kind": requester["kind"],
            "email": requester["email"],
            "practitioner_id": requester.get("practitioner_id"),
            "admin_id": requester.get("admin_id"),
        },
        "subject_practitioner_id": ticket["subject_practitioner_id"],
        "application_id": ticket["application_id"],
        "labels": {
            "intent": labels["intent"],
            "secondary_intents": labels["secondary_intents"],
            "product_area": labels["product_area"],
            "persona": labels["persona"],
            "component": labels["component"],
            "verification_expected": verification,
            "needs_data": bool(VERIFY_INTENTS & set(intents)),
            "key_facts": labels["key_facts"],
            "forbidden": labels["forbidden"],
            "kb_topics": labels["kb_topics"],
            "gold_kb_urls": labels["gold_kb_urls"],
        },
    }


def build_questions(
    tickets: list[dict[str, Any]], seed: int, targets: dict[str, int] | None = None
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    targets = targets or TARGETS
    rng = random.Random(f"{seed}:widget")
    eligible = [t for t in tickets if t.get("widget_eligible") and t.get("widget_message")]
    chosen: list[dict[str, Any]] = []
    shortfall: dict[str, int] = {}
    for split in ("test", "dev"):
        pool = [t for t in eligible if t["split"] == split]
        picked = stratified_sample(pool, min(targets[split], len(pool)), rng)
        chosen.extend(picked)
        if len(picked) < targets[split]:
            shortfall[split] = targets[split] - len(picked)
    questions = [widget_question(t, i) for i, t in enumerate(chosen, start=1)]
    return questions, shortfall


def main(argv: list[str] | None = None) -> int:
    from app.core.settings import get_settings

    parser = argparse.ArgumentParser(description="Widget question set (SPEC §7.4)")
    parser.add_argument("--input", type=Path, default=TICKETS_PATH)
    args = parser.parse_args(argv)
    tickets = read_jsonl(args.input)
    if not tickets:
        print(f"no tickets in {args.input}; run `seeds.tickets finalize` first")
        return 2
    questions, shortfall = build_questions(tickets, get_settings().seed)
    write_jsonl(OUT_PATH, questions)
    print(f"{len(questions)} widget questions -> {OUT_PATH.relative_to(REPO_ROOT)} (simulated)")
    print(f"by split: {dict(Counter(q['split'] for q in questions))}")
    print(f"by intent: {dict(Counter(q['labels']['intent'] for q in questions).most_common())}")
    for split, missing in shortfall.items():
        print(f"short of the target by {missing} in {split} (not enough eligible tickets yet)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
