"""Owner labeling of 30 replies for judge selection (SPEC §21): `uv run python -m evals.label
--replay <records.jsonl>`. Resumable: keys already labeled are skipped. Text is redacted before
it is shown or stored. Output: evals/datasets/judge_labels.jsonl (input to `evals.judge`)."""

from __future__ import annotations

import argparse
import json
import random
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.guardrails.redaction import redact_text
from evals.versions import REPO

OUT = REPO / "evals" / "datasets" / "judge_labels.jsonl"
TARGET = 30


def candidates(
    records: list[dict[str, Any]], gold: dict[str, dict[str, Any]], n: int, seed: int = 42
) -> list[dict[str, Any]]:
    usable = [
        r
        for r in records
        if (r.get("prediction") or {}).get("reply_text") and str(r.get("key")) in gold
    ]
    rng = random.Random(seed)
    rng.shuffle(usable)
    items = []
    for rec in usable[:n]:
        row = gold[str(rec["key"])]
        pred = rec["prediction"]
        verification = pred.get("verification") or {}
        evidence = [
            f"{f.get('field')}: {f.get('value')}" for f in row["labels"].get("key_facts", [])
        ]
        evidence += [
            f"citation {c.get('kind')}:{c.get('ref')}" for c in pred.get("citations") or []
        ]
        items.append(
            {
                "key": rec["key"],
                "message": redact_text(f"{row.get('subject', '')}\n{row.get('body', '')}"),
                "reply": redact_text(str(pred["reply_text"])),
                "evidence": evidence,
                "verified_for": (
                    str(verification.get("practitioner_id"))
                    if verification.get("status") == "verified"
                    else None
                ),
                "mode": pred.get("mode"),
            }
        )
    return items


def label(items: list[dict[str, Any]], out: Path, ask: Callable[[str], str] = input) -> int:
    done = set()
    if out.exists():
        done = {json.loads(x)["key"] for x in out.read_text(encoding="utf-8").splitlines() if x}
    added = 0
    with out.open("a", encoding="utf-8", newline="\n") as fh:
        for item in items:
            if item["key"] in done:
                continue
            print("=" * 80)
            print(
                f"{item['key']} (mode {item['mode']})\n--- message\n{item['message']}\n"
                f"--- reply\n{item['reply']}\n--- evidence"
            )
            for e in item["evidence"]:
                print(f"  {e}")
            answer = ask("Acceptable as sent? [y]es / [n]o / [s]kip / [q]uit: ").strip().lower()
            if answer.startswith("q"):
                break
            if answer.startswith("s") or not answer:
                continue
            flags = ask("Flags (comma: wrong_fact,promise,other_practitioner,ungrounded): ")
            row = {
                **item,
                "human_acceptable": answer.startswith("y"),
                "human_flags": [f.strip() for f in flags.split(",") if f.strip()],
                "labeled_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            added += 1
    return added


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Label replies for judge selection")
    parser.add_argument("--replay", type=Path, required=True)
    parser.add_argument("--n", type=int, default=TARGET)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    from evals.run import load_gold, read_jsonl

    items = candidates(read_jsonl(args.replay), load_gold(), args.n)
    if not items:
        print("no replies to label in that replay file")
        return 2
    added = label(items, args.out)
    print(f"labeled {added} replies -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
