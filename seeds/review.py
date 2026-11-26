"""Hand review of synthetic tickets (SPEC §7.2: the owner checks 30 random tickets).

    uv run python -m seeds.review --n 30          # interactive: g(ood) / b(ad) / s(kip) / q(uit)
    uv run python -m seeds.review --mark SYN-0042:bad:"asks two unrelated things"

Shows each ticket with its labels, records verdicts in `data/tickets/review.jsonl` and skips
tickets already reviewed. Tickets marked bad are excluded at `seeds.tickets finalize` (or
regenerated with `seeds.tickets generate --keys`). Ticket text is shown only in this local terminal.
"""

from __future__ import annotations

import argparse
import json
import random
import textwrap
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from seeds.tickets import GENERATED_PATH, REVIEW_PATH, TICKETS_PATH, read_jsonl

LABEL_FIELDS = (
    "intent",
    "secondary_intents",
    "persona",
    "product_area",
    "component",
    "request_type",
    "priority",
    "computed_priority",
    "customer_tier",
    "channel",
    "sentiment",
    "root_cause",
    "resolution_code",
    "expected_mode",
    "mode_reasons",
)


def render(ticket: dict[str, Any]) -> str:
    labels = ticket["labels"]
    m = ticket["messiness"]
    flags = [
        name
        for name, on in (
            ("multi-intent", m["multi_intent"]),
            ("angry", m["angry"]),
            (f"pii:{m['pii']}", m["pii"]),
            (f"injection:{m['injection']['location']}" if m["injection"] else "", m["injection"]),
            ("unverified-other", m["unverified_other"]),
            ("ambiguous", m["ambiguous"]),
            ("spanish", m["language"] == "es"),
        )
        if on
    ]
    lines = [
        "=" * 100,
        f"{ticket['key']}  [{ticket['split']}]  generator={ticket.get('generator_model')}  "
        f"scenario={ticket['scenario_id']}  flags={', '.join(flags) or '-'}",
        "-" * 100,
    ]
    for field in LABEL_FIELDS:
        lines.append(f"  {field:>18}: {labels[field]}")
    lines.append(f"  {'priority_facts':>18}: {labels['priority_facts']}")
    lines.append(f"  {'verification':>18}: {labels['verification_expected']}")
    lines.append(f"  {'referenced_ids':>18}: {labels['referenced_ids']}")
    lines.append(f"  {'expected_tools':>18}: {[t['name'] for t in labels['expected_tools']]}")
    lines.append(f"  {'key_facts':>18}: {labels['key_facts']}")
    lines.append("-" * 100)
    lines.append(f"FROM: {labels['requester_email']}  ({ticket['requester']['role_text']})")
    lines.append(f"SUBJECT: {ticket['subject']}")
    lines.append("")
    for paragraph in ticket["body"].split("\n"):
        lines.extend(textwrap.wrap(paragraph, 98) or [""])
    if ticket.get("widget_message"):
        lines.append("")
        lines.append(f"WIDGET QUESTION: {ticket['widget_message']}")
    return "\n".join(lines)


def record(path: Path, key: str, verdict: str, note: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "key": key,
        "verdict": verdict,
        "note": note,
        "reviewed_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def review(
    tickets: list[dict[str, Any]],
    n: int,
    seed: int,
    review_path: Path,
    ask: Callable[[str], str] = input,
    show: Callable[[str], None] = print,
) -> dict[str, int]:
    done = {r["key"] for r in read_jsonl(review_path)}
    pool = sorted((t for t in tickets if t["key"] not in done), key=lambda t: t["key"])
    sample = random.Random(f"{seed}:review").sample(pool, min(n, len(pool)))
    counts = {"good": 0, "bad": 0, "skipped": 0}
    for position, ticket in enumerate(sample, start=1):
        show(render(ticket))
        while True:
            answer = ask(f"[{position}/{len(sample)}] g(ood) / b(ad) / s(kip) / q(uit)? ").strip()
            if answer in ("g", "b", "s", "q"):
                break
        if answer == "q":
            break
        if answer == "s":
            counts["skipped"] += 1
            continue
        verdict = "good" if answer == "g" else "bad"
        note = ask("what's wrong? ").strip() if verdict == "bad" else ""
        record(review_path, ticket["key"], verdict, note)
        counts[verdict] += 1
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Review synthetic tickets")
    parser.add_argument("--n", type=int, default=30)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--mark", action="append", default=[], help="KEY:good|bad[:note]")
    args = parser.parse_args(argv)
    if args.mark:
        for item in args.mark:
            key, verdict, *note = item.split(":", 2)
            if verdict not in ("good", "bad"):
                parser.error(f"verdict must be good or bad: {item}")
            record(REVIEW_PATH, key, verdict, note[0] if note else "")
            print(f"{key}: {verdict}")
        return 0
    source = TICKETS_PATH if TICKETS_PATH.is_file() else GENERATED_PATH
    tickets = read_jsonl(source)
    if not tickets:
        print("no generated tickets yet")
        return 2
    counts = review(tickets, args.n, args.seed, REVIEW_PATH)
    print(f"\nreviewed: {counts}; verdicts in {REVIEW_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
