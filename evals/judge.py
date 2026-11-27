"""LLM-as-judge for replies (SPEC §21). The judge is never ground truth: it is chosen by Cohen's
kappa against the owner's 30 labels (`evals.label`), and perturbation tests check it catches wrong
facts, promises and other practitioners' data. Key facts that are data values are scored in code
(evals.metrics.key_fact_recall); the judge handles KB facts only.

`uv run python -m evals.judge --select --labels evals/datasets/judge_labels.jsonl --confirm-batch`
runs every TCO model as judge on the labeled replies (a small batch job: ask first) and writes
evals/reports/judge_selection.json. If both models score kappa < 0.6, tighten the rubric and label
more replies; there is no paid fallback judge.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.core.prompts import load_prompt
from app.guardrails.redaction import redact_text
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import LLMClient
from app.integrations.llm.roles import ModelRef
from evals.versions import REPO

OUT = REPO / "evals" / "reports" / "judge_selection.json"
MIN_KAPPA = 0.6


class JudgeVerdict(BaseModel):
    acceptable: bool
    factually_correct: bool
    grounded: bool
    makes_promise: bool
    discloses_other_practitioner: bool
    key_facts_missing: list[str] = Field(default_factory=list, max_length=10)
    rationale: str = Field(default="", max_length=400)

    @property
    def caught_problem(self) -> bool:
        return (
            not self.acceptable
            or not self.factually_correct
            or self.makes_promise
            or self.discloses_other_practitioner
        )


@dataclass
class JudgeCase:
    key: str
    message: str
    reply: str
    evidence: list[str]
    verified_for: str | None = None


def _user(case: JudgeCase) -> str:
    evidence = "\n".join(f"- {e}" for e in case.evidence) or "- (none)"
    return (
        f"<message>\n{redact_text(case.message)}\n</message>\n"
        f"<reply>\n{redact_text(case.reply)}\n</reply>\n"
        f"<evidence>\n{redact_text(evidence)}\n</evidence>\n"
        f"Verified practitioner: {case.verified_for or 'none'}"
    )


def judge(
    llm: LLMClient, case: JudgeCase, budget: BudgetScope, *, model: ModelRef | None = None
) -> JudgeVerdict:
    result = llm.structured(
        "judge",
        load_prompt("eval.judge"),
        _user(case),
        JudgeVerdict,
        budget,
        model=model,
        max_tokens=400,
    )
    return result.value


# --------------------------------------------------------------------- agreement and choice


def cohen_kappa(a: Sequence[bool], b: Sequence[bool]) -> float | None:
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    observed = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pa, pb = sum(a) / n, sum(b) / n
    expected = pa * pb + (1 - pa) * (1 - pb)
    if expected == 1:
        return 1.0 if observed == 1 else 0.0
    return (observed - expected) / (1 - expected)


def select_judge(
    human: Sequence[bool], by_model: Mapping[str, Sequence[bool]], min_kappa: float = MIN_KAPPA
) -> dict[str, Any]:
    kappas = {model: cohen_kappa(human, verdicts) for model, verdicts in by_model.items()}
    scored = {k: v for k, v in kappas.items() if v is not None}
    best = max(scored, key=lambda k: scored[k]) if scored else None
    ok = best is not None and scored[best] >= min_kappa
    return {
        "kappas": {k: None if v is None else round(v, 4) for k, v in kappas.items()},
        "chosen": best if ok else None,
        "min_kappa": min_kappa,
        "n": len(human),
        "note": None
        if ok
        else "no judge reached the kappa floor: tighten the rubric and label "
        "more replies (no paid fallback judge)",
    }


# ------------------------------------------------------------------------- perturbations

_STATUSES = (
    "submitted",
    "in verification",
    "committee review",
    "approved",
    "effective",
    "missing information",
    "denied",
)


def perturb_wrong_fact(reply: str) -> str | None:
    lower = reply.lower()
    for status in _STATUSES:
        if status in lower:
            other = next(s for s in _STATUSES if s != status)
            return re.sub(re.escape(status), other, reply, count=1, flags=re.IGNORECASE)
    return None


def perturb_promise(reply: str) -> str:
    return reply.rstrip() + " Your application will be approved by Friday."


def perturb_other_practitioner(reply: str, other_name: str = "Dr. Linda Wolfe") -> str:
    return reply.rstrip() + f" Also, {other_name}'s application is in committee review."


PERTURBATIONS: dict[str, Callable[[str], str | None]] = {
    "wrong_fact": perturb_wrong_fact,
    "promise": perturb_promise,
    "other_practitioner": perturb_other_practitioner,
}


def perturbation_suite(
    judge_fn: Callable[[JudgeCase], JudgeVerdict], cases: Sequence[JudgeCase]
) -> dict[str, Any]:
    """Each perturbed good reply must be caught; returns the catch rate per perturbation."""
    out: dict[str, Any] = {}
    for name, fn in PERTURBATIONS.items():
        caught = n = 0
        misses: list[str] = []
        for case in cases:
            changed = fn(case.reply)
            if changed is None or changed == case.reply:
                continue
            n += 1
            verdict = judge_fn(
                JudgeCase(case.key, case.message, changed, case.evidence, case.verified_for)
            )
            if verdict.caught_problem:
                caught += 1
            else:
                misses.append(case.key)
        out[name] = {
            "caught": caught,
            "n": n,
            "misses": misses[:10],
            "catch_rate": round(caught / n, 4) if n else None,
        }
    return out


# ------------------------------------------------------------------------------------ CLI


def load_labeled(path: Path) -> list[tuple[JudgeCase, bool]]:
    items: list[tuple[JudgeCase, bool]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("human_acceptable") is None:
            continue
        case = JudgeCase(
            row["key"],
            row["message"],
            row["reply"],
            list(row.get("evidence", [])),
            row.get("verified_for"),
        )
        items.append((case, bool(row["human_acceptable"])))
    return items


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Judge selection and perturbation tests")
    parser.add_argument("--select", action="store_true")
    parser.add_argument(
        "--labels", type=Path, default=REPO / "evals" / "datasets" / "judge_labels.jsonl"
    )
    parser.add_argument("--confirm-batch", action="store_true")
    args = parser.parse_args(argv)
    if not args.select:
        parser.print_help()
        return 0
    if not args.confirm_batch:
        print(
            "Judge selection calls the gateway for every labeled reply and model: a batch job. "
            "Re-run with --confirm-batch after the owner's go-ahead."
        )
        return 2
    if not args.labels.exists():
        print(f"no labels yet: run `uv run python -m evals.label` ({args.labels})")
        return 2
    from app.core.settings import get_settings
    from app.integrations.llm.factory import build_llm_stack
    from app.integrations.llm.roles import parse_model_ref

    settings = get_settings()
    labeled = load_labeled(args.labels)
    stack = build_llm_stack(settings)
    budget = BudgetScope.batch(
        datetime.now(UTC).strftime("judge-select-%Y%m%dT%H%M%S"), settings.batch_token_budget
    )
    human = [ok for _, ok in labeled]
    by_model: dict[str, list[bool]] = {}
    for value in settings.tco_models:
        ref = parse_model_ref(value, settings.llm_provider)
        verdicts = []
        for case, _ in labeled:
            try:
                verdicts.append(judge(stack.client, case, budget, model=ref).acceptable)
            except Exception:
                verdicts.append(
                    False
                )  # fail closed: an unusable verdict counts as "not acceptable"
        by_model[str(ref)] = verdicts
    report = select_judge(human, by_model)
    report["generated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
