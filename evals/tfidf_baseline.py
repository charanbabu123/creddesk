"""TF-IDF + logistic-regression triage baseline (SPEC §7.2, §20).

Trained on the dev split, scored on the test split, on redacted ticket text. If it scores close to
the LLM, the dataset is too easy; it is also the zero-GPU reference in the model comparison and
the starting point for distilling triage later.

Per field: accuracy with a Wilson 95% interval and macro-F1, overall and split by generator model
(ADR-000 R24). Writes `evals/reports/tfidf_baseline.json` and `.md`. Not to be confused with
`evals/baseline.json` (the eval regression baseline).

CLI: `uv run python -m evals.tfidf_baseline`
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from app.guardrails.redaction import redact_text
from evals.stats import accuracy, macro_f1, wilson

REPO_ROOT = Path(__file__).resolve().parents[1]
TICKETS_PATH = REPO_ROOT / "data" / "tickets" / "tickets.jsonl"
REPORT_DIR = REPO_ROOT / "evals" / "reports"
FIELDS = (
    "intent",
    "product_area",
    "persona",
    "component",
    "request_type",
    "sentiment",
    "priority",
)


def ticket_text(ticket: dict[str, Any]) -> str:
    return redact_text(f"{ticket['subject']}\n{ticket['body']}")


def _scores(gold: list[str], pred: list[str]) -> dict[str, Any]:
    correct = sum(g == p for g, p in zip(gold, pred, strict=True))
    lo, hi = wilson(correct, len(gold))
    return {
        "n": len(gold),
        "accuracy": round(accuracy(gold, pred), 4),
        "accuracy_ci95": [round(lo, 4), round(hi, 4)],
        "macro_f1": round(macro_f1(gold, pred), 4),
    }


def run_baseline(tickets: list[dict[str, Any]]) -> dict[str, Any]:
    train = [t for t in tickets if t["split"] == "dev"]
    test = [t for t in tickets if t["split"] == "test"]
    if not train or not test:
        raise ValueError("need tickets in both the dev and test splits")
    vectorizer = TfidfVectorizer(ngram_range=(1, 2), min_df=2, sublinear_tf=True)
    x_train = vectorizer.fit_transform([ticket_text(t) for t in train])
    x_test = vectorizer.transform([ticket_text(t) for t in test])
    generators = sorted({t.get("generator_model", "unknown") for t in test})
    fields: dict[str, Any] = {}
    for field in FIELDS:
        y_train = [t["labels"][field] for t in train]
        gold = [t["labels"][field] for t in test]
        if len(set(y_train)) < 2:
            fields[field] = {"skipped": "fewer than two classes in dev"}
            continue
        model = LogisticRegression(max_iter=2000, class_weight="balanced")
        model.fit(x_train, y_train)
        pred = [str(p) for p in model.predict(x_test)]
        entry = _scores(gold, pred)
        entry["majority_class_accuracy"] = round(Counter(gold).most_common(1)[0][1] / len(gold), 4)
        entry["by_generator"] = {
            g: _scores(
                [y for y, t in zip(gold, test, strict=True) if t.get("generator_model") == g],
                [y for y, t in zip(pred, test, strict=True) if t.get("generator_model") == g],
            )
            for g in generators
        }
        fields[field] = entry
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": "TF-IDF (1-2 grams, min_df 2, sublinear) + logistic regression (balanced)",
        "text": "redacted subject + body",
        "train": {"split": "dev", "n": len(train)},
        "test": {"split": "test", "n": len(test)},
        "dataset": "synthetic tickets (SPEC §7.2); distributions are assumptions",
        "fields": fields,
    }


def to_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# TF-IDF triage baseline",
        "",
        f"Synthetic dataset (distributions are assumptions). Trained on dev "
        f"(n={report['train']['n']}), scored on test (n={report['test']['n']}), on redacted text. "
        f"Model: {report['model']}. Generated {report['generated_at']}.",
        "",
        "| field | accuracy | 95% CI | macro-F1 | majority class | by generator (accuracy) |",
        "|---|---|---|---|---|---|",
    ]
    for field, entry in report["fields"].items():
        if "skipped" in entry:
            lines.append(f"| {field} | — | — | — | — | skipped: {entry['skipped']} |")
            continue
        lo, hi = entry["accuracy_ci95"]
        by_gen = ", ".join(
            f"{g}: {s['accuracy']:.2f} (n={s['n']})" for g, s in entry["by_generator"].items()
        )
        lines.append(
            f"| {field} | {entry['accuracy']:.3f} | {lo:.3f} to {hi:.3f} | {entry['macro_f1']:.3f} "
            f"| {entry['majority_class_accuracy']:.3f} | {by_gen} |"
        )
    lines += [
        "",
        "If an LLM's triage scores close to these numbers, the dataset is too easy (SPEC §7.2).",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TF-IDF + logistic regression triage baseline")
    parser.add_argument("--input", type=Path, default=TICKETS_PATH)
    parser.add_argument("--out", type=Path, default=REPORT_DIR)
    args = parser.parse_args(argv)
    tickets = [
        json.loads(line)
        for line in args.input.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    report = run_baseline(tickets)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "tfidf_baseline.json").write_text(
        json.dumps(report, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    markdown = to_markdown(report)
    (args.out / "tfidf_baseline.md").write_text(markdown, encoding="utf-8", newline="\n")
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
