"""Synthetic tickets CLI (SPEC §7.2).

    uv run python -m seeds.tickets plan                      # deterministic seeds + labels
    uv run python -m seeds.tickets generate --job-id gen-trial-1 --limit 20
    uv run python -m seeds.tickets generate --job-id gen-full-1 --full-run-approved
    uv run python -m seeds.tickets generate --job-id gen-fix-1 --keys SYN-0007,SYN-0042
    uv run python -m seeds.tickets finalize [--sample 20]

`generate` is a batch job (CLAUDE.md rule 14, SPEC §30): more than 25 tickets needs
`--full-run-approved`, given only after the owner's OK and the gateway owner's confirmation. It
runs under its own `batch:<job-id>` budget (BATCH_TOKEN_BUDGET), respects BIFROST_MAX_CONCURRENCY,
and prints tokens and elapsed time. Ticket text is never printed.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.settings import get_settings
from app.guardrails.redaction import redact_text
from seeds.credentialing import REPO_ROOT, read_world
from seeds.taxonomy import load_taxonomy
from seeds.ticket_plan import Planner, TicketSeed, largest_remainder, plan_summary

DATA = REPO_ROOT / "data" / "tickets"
SEEDS_PATH = DATA / "seeds.jsonl"
GENERATED_PATH = DATA / "generated.jsonl"
FAILED_PATH = DATA / "failed.jsonl"
REVIEW_PATH = DATA / "review.jsonl"
TICKETS_PATH = DATA / "tickets.jsonl"
FAST_SUITE_PATH = DATA / "fast_suite.json"
DUPLICATES_PATH = DATA / "duplicates.json"
SAMPLE_PATH = REPO_ROOT / "seeds" / "samples" / "tickets.sample.jsonl"
TRIAL_LIMIT = 25
DEDUPE_THRESHOLD = 0.95
FAST_SUITE_SIZE = 60


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    path.write_text(text, encoding="utf-8", newline="\n")


def load_seeds(path: Path = SEEDS_PATH) -> list[TicketSeed]:
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; run `uv run python -m seeds.tickets plan`")
    return [TicketSeed.model_validate(row) for row in read_jsonl(path)]


# ---------------------------------------------------------------------- plan


def cmd_plan(args: argparse.Namespace) -> int:
    settings = get_settings()
    seed = settings.seed if args.seed is None else args.seed
    world = read_world()
    if world.meta.seed != seed:
        print(f"world.json was built with seed {world.meta.seed}, not {seed}", file=sys.stderr)
        return 2
    seeds = Planner(world, seed).plan(args.n)
    write_jsonl(SEEDS_PATH, [s.model_dump(mode="json") for s in seeds])
    print(f"{len(seeds)} ticket seeds written to {SEEDS_PATH.relative_to(REPO_ROOT)} (seed {seed})")
    print(json.dumps(plan_summary(seeds), indent=1))
    return 0


# ---------------------------------------------------------------------- generate


def cmd_generate(args: argparse.Namespace) -> int:
    from app.guardrails.llm_guard import PIIGuardProvider
    from app.integrations.llm.budget import BudgetScope
    from app.integrations.llm.factory import build_llm_stack
    from seeds.generate import Generator, drop_keys

    settings = get_settings()
    if not settings.bifrost_base_url:
        print("BIFROST_BASE_URL is not set", file=sys.stderr)
        return 2
    seeds = load_seeds()
    keys = {k.strip() for k in args.keys.split(",")} if args.keys else None
    if keys:
        unknown = keys - {s.key for s in seeds}
        if unknown:
            print(f"unknown keys: {sorted(unknown)}", file=sys.stderr)
            return 2
        seeds = [s for s in seeds if s.key in keys]
    planned = len(seeds) if args.limit is None else min(args.limit, len(seeds))
    if planned > TRIAL_LIMIT and not args.full_run_approved:
        print(
            f"{planned} tickets is more than a {TRIAL_LIMIT}-ticket trial. Batch jobs that "
            "size need the owner's OK and the gateway owner's confirmation; then pass "
            "--full-run-approved.",
            file=sys.stderr,
        )
        return 2

    stack = build_llm_stack(settings)
    guard = PIIGuardProvider(stack.transport.provider)
    stack.transport.provider = guard
    if stack.engine is None:
        print("warning: Postgres is down; the batch budget is tracked in memory only")
    budget = BudgetScope.batch(args.job_id, settings.batch_token_budget)
    if keys:
        dropped = drop_keys(GENERATED_PATH, keys)
        print(f"regenerating {len(keys)} ticket(s); dropped {dropped} earlier record(s)")
    gen = Generator(
        stack.client,
        stack.client.roles,
        load_taxonomy(),
        budget,
        GENERATED_PATH,
        failed_path=FAILED_PATH,
        concurrency=settings.bifrost_max_concurrency,
        attempt_offset=args.attempt_offset
        if args.attempt_offset is not None
        else (10 if keys else 0),
    )
    used_before = stack.recorder.used(budget.key)  # type: ignore[attr-defined]
    print(
        f"job {budget.key}: budget {budget.limit:,} tokens ({used_before:,} used before this run); "
        f"generators {[m.model for m in stack.client.roles.generators]}; "
        f"concurrency {settings.bifrost_max_concurrency}",
        flush=True,
    )
    stats = gen.run(seeds, limit=args.limit)
    used_after = stack.recorder.used(budget.key)  # type: ignore[attr-defined]
    print("\n--- generation summary ---")
    print(f"done {stats.done}, failed {stats.failed}, already done {stats.skipped_existing}")
    if stats.stopped_reason:
        print(f"stopped early: {stats.stopped_reason}")
    print(f"elapsed {stats.elapsed_s:,.1f} s")
    for model, ms in sorted(stats.by_model.items()):
        per = (ms.tokens_in + ms.tokens_out) / ms.tickets if ms.tickets else 0
        secs = ms.seconds / max(ms.tickets, 1)
        print(
            f"  {model}: {ms.tickets} tickets, {ms.calls} calls, {ms.validator_rejections} "
            f"validator rejections, tokens in {ms.tokens_in:,} / out {ms.tokens_out:,} "
            f"({per:,.0f} per ticket), {secs:,.1f} s per ticket (wall, incl. retries)"
        )
    print(f"tokens charged to {budget.key} this run (ledger): {used_after - used_before:,}")
    print(f"PII guard blocks: {guard.blocked}")
    for key, problems in sorted(stats.failures.items()):
        print(f"  failed {key}: {problems[-1]}")
    return 0 if stats.stopped_reason is None else 1


# ---------------------------------------------------------------------- finalize


def _cosine_duplicates(
    records: list[dict[str, Any]], threshold: float
) -> list[tuple[str, str, float]]:
    import numpy as np

    from app.integrations.embeddings.factory import build_embedder
    from app.integrations.llm.budget import BudgetScope

    if len(records) < 2:
        return []
    settings = get_settings()
    scope = BudgetScope.batch(
        f"ticket-dedupe-{datetime.now(UTC):%Y%m%dT%H%M%S}", settings.batch_token_budget
    )
    embedder = build_embedder(settings, scope=scope)
    texts = [redact_text(f"{r['subject']}\n{r['body']}") for r in records]
    vectors = np.array(embedder.embed_documents(texts), dtype=float)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    vectors = vectors / np.where(norms == 0, 1, norms)
    sims = vectors @ vectors.T
    pairs = []
    for i in range(len(records)):
        for j in range(i + 1, len(records)):
            if sims[i, j] > threshold:
                pairs.append((records[i]["key"], records[j]["key"], float(sims[i, j])))
    return pairs


def stratified_sample(
    rows: list[dict[str, Any]], n: int, rng: random.Random, must: list[str] | None = None
) -> list[dict[str, Any]]:
    """`n` rows spread across intents; keys in `must` are always included."""
    chosen = [r for r in rows if r["key"] in set(must or [])]
    rest = [r for r in rows if r not in chosen]
    by_intent: dict[str, list[dict[str, Any]]] = {}
    for row in rest:
        by_intent.setdefault(row["labels"]["intent"], []).append(row)
    remaining = n - len(chosen)
    if remaining > 0 and rest:
        weights = {k: len(v) / len(rest) for k, v in by_intent.items()}
        counts = largest_remainder(weights, min(remaining, len(rest)))
        for intent, k in counts.items():
            group = by_intent[intent]
            chosen.extend(rng.sample(group, min(k, len(group))))
    return sorted(chosen, key=lambda r: r["key"])[: max(n, len(must or []))]


def cmd_finalize(args: argparse.Namespace) -> int:
    seeds = {s.key: s for s in load_seeds()}
    generated = read_jsonl(GENERATED_PATH)
    reviews = {r["key"]: r for r in read_jsonl(REVIEW_PATH)}
    bad = {k for k, r in reviews.items() if r.get("verdict") == "bad"}
    records = [r for r in generated if r["key"] in seeds and r["key"] not in bad]
    records.sort(key=lambda r: r["index"])

    pairs = _cosine_duplicates(records, DEDUPE_THRESHOLD)
    duplicates = {later for _, later, _ in pairs}
    DUPLICATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    DUPLICATES_PATH.write_text(
        json.dumps(
            [{"kept": a, "dropped": b, "cosine": round(c, 4)} for a, b, c in pairs], indent=1
        )
        + "\n",
        encoding="utf-8",
    )
    final = [r for r in records if r["key"] not in duplicates]
    write_jsonl(TICKETS_PATH, final)

    rng = random.Random(f"{get_settings().seed}:fast-suite")
    dev = [r for r in final if r["split"] == "dev"]
    fast = stratified_sample(dev, min(FAST_SUITE_SIZE, len(dev)), rng)
    FAST_SUITE_PATH.write_text(
        json.dumps({"source": "dev", "keys": [r["key"] for r in fast]}, indent=1) + "\n",
        encoding="utf-8",
    )

    print(
        f"planned {len(seeds)}, generated {len(generated)}, marked bad {len(bad)}, "
        f"near-duplicates dropped {len(duplicates)} (cosine > {DEDUPE_THRESHOLD})"
    )
    print(f"final tickets: {len(final)} -> {TICKETS_PATH.relative_to(REPO_ROOT)}")
    print(f"splits: {dict(Counter(r['split'] for r in final))}")
    print(f"generators: {dict(Counter(r['generator_model'] for r in final))}")
    print(f"fast suite: {len(fast)} dev tickets -> {FAST_SUITE_PATH.relative_to(REPO_ROOT)}")
    missing = len(seeds) - len(generated)
    if missing:
        print(f"not generated yet: {missing}")

    if args.sample:
        must: list[str] = []
        for flag in ("injection", "pii"):
            match = next((r["key"] for r in final if r["messiness"][flag] is not None), None)
            if match:
                must.append(match)
        sample = stratified_sample(final, args.sample, random.Random("sample"), must)
        write_jsonl(SAMPLE_PATH, sample)
        print(f"sample of {len(sample)} -> {SAMPLE_PATH.relative_to(REPO_ROOT)} (commit it)")
    return 0


# ---------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synthetic tickets (SPEC §7.2)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_plan = sub.add_parser("plan", help="deterministic seeds and labels (no LLM)")
    p_plan.add_argument("--seed", type=int, default=None)
    p_plan.add_argument("--n", type=int, default=None)
    p_gen = sub.add_parser("generate", help="LLM text generation (a batch job)")
    p_gen.add_argument("--job-id", required=True, help="budget key suffix, e.g. gen-trial-1")
    p_gen.add_argument("--limit", type=int, default=None)
    p_gen.add_argument("--keys", default=None, help="comma-separated keys to (re)generate")
    p_gen.add_argument("--attempt-offset", type=int, default=None)
    p_gen.add_argument("--full-run-approved", action="store_true")
    p_fin = sub.add_parser("finalize", help="dedupe, splits, fast suite, sample")
    p_fin.add_argument("--sample", type=int, default=0)
    args = parser.parse_args(argv)
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "generate":
        return cmd_generate(args)
    return cmd_finalize(args)


if __name__ == "__main__":
    raise SystemExit(main())
