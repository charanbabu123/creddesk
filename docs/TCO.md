# Model comparison and cost (TCO) — v1, 2026-11-27

Both models run on a self-hosted OpenAI-compatible gateway (vLLM) whose GPUs are shared with production
systems. There is no per-token price: cost per ticket is a share of GPU time computed from measured
throughput, plus operations time. Every input marked **assumption** comes from `config/pricing.yaml` and
is editable on the dashboard's Methodology page.

**Status: the accuracy comparison has NOT RUN.** The gateway's chat models have been unavailable for
CredDesk's calls since the afternoon of 2026-11-26 (gemma3-12b returns 400 on every call; qwen3-14b
answers but reports about 16,000 prompt tokens per call and takes about 30 s; re-checked 2026-11-27).
The comparison is also a batch job that waits for the owner's go-ahead and the gateway owner's
confirmation of quota, concurrency and overnight runs (CLAUDE.md rule 14).
`evals/reports/tco_latest.json` records `status: not_run`.

## What is measured

### Gateway capability probe (measured 2026-11-26 morning, synthetic prompts; `docs/PROVIDER_CAPABILITIES.md`)

| model | output per benchmark request | p50 latency (c=1) | tokens/s per request (c=1) | aggregate at c=2 | notes |
|---|---|---|---|---|---|
| gemma3-12b | 180 tokens (c=1), 184 (c=2), within the 200 cap | 3.0 s | 59.5 | ~109 tok/s | no tool-call parser → JSON-action protocol |
| qwen3-14b | 516 tokens (c=1), 518 (c=2): ignores the 200 cap | 9.2 s | 56.1 | no gain (upstream serializes) | thinking can't be turned off; reasoning stripped, counted in budgets |

Qwen's latency isn't directly comparable to Gemma's: it generated nearly three times as much output per
request. Per-token throughput was comparable. These are benchmark generations, not triage calls.

### Zero-GPU reference (measured 2026-11-27, **template text**)

TF-IDF + logistic regression, trained on dev, scored on the 500 test tickets
(`uv run python -m evals.tco --write-empty`):

| field | accuracy |
|---|---|
| intent (macro-F1 0.882) | 0.940 |
| product_area | 0.964 |
| persona | 0.966 |
| component | 0.952 |
| request_type | 0.958 |
| sentiment | 0.930 |
| priority | 0.934 |

Cost: 0 GPU. Caveat: the ticket text is rendered deterministically from the labels (template text, not
LLM-generated), so it is far easier than real tickets. This row shows the dataset is too easy for a
meaningful model comparison until LLM-generated text exists (Phase 1's generation run is blocked by the
same gateway problem). It is not evidence about real-ticket accuracy.

## How the comparison runs (`evals/tco.py`)

`uv run python -m evals.tco --confirm-batch` (only after both approvals):
- Each model in `TCO_MODELS` triages the same ≥ 200 test tickets through `app.replay` with
  `MODEL_TRIAGE` set for that subprocess. Same prompts, temperature 0.
- Chunks of 25 tickets are checkpoints: a rerun with `--run-name` resumes; progress and ETA print per chunk.
- Measured per model: per-field accuracy, intent macro-F1, P0/P1 fact recall, schema-valid rate, repair
  rate (when the replay records it), latency p50/p95, tickets per hour (sequential, concurrency 1;
  concurrency 2 is not measured yet).

## Cost per 1,000 tickets (formula)

```
cost_per_1k = 1000 × gpu_hourly_usd / measured_tickets_per_hour
            + 1000 × ops_hours_per_month × ops_hourly_usd / tickets_per_month
```

| input | value | label |
|---|---|---|
| gpu_hourly_usd | 1.20 | assumption (mid-range on-demand price for a 24–48 GB card) |
| GPU shared with production | yes | measured throughput is indicative only |
| ops_hours_per_month | 4 | assumption |
| ops_hourly_usd | 85 | assumption |
| tickets_per_month | 2,000 | assumption |

The ops term is **$170 per 1,000 tickets** under these assumptions, and it dominates. The GPU term
needs measured triage throughput. As an **illustration only** (not a triage measurement): if one triage
call took the probe's 3.0 s p50 sequentially, that would be 1,200 tickets/hour and $1.00 of GPU per
1,000 tickets.

## Token budgets (proposal pending)

Tokens per ticket are **not measured yet** (they come from the replay's `tokens_in`/`tokens_out`). Once a
fast-suite replay runs on healthy models, set `DAILY_TOKEN_BUDGET` to about 3× the expected daily
tickets × measured p95 tokens per ticket, and `BATCH_TOKEN_BUDGET` to the batch size × p95 × 1.5.
Qwen's hidden reasoning tokens are charged by an estimate (ADR-006), so budget for it separately.

## Recommendation (PROVISIONAL, not supported by an accuracy comparison yet)

- **Triage:** gemma3-12b, provisionally. It respected the output cap, was about 3× faster per request in
  the probe (re-probed 2026-11-27 after the gateway fix: p50 3.2 s vs 8.9 s for qwen3-14b), and
  triage needs short structured output. On the 60-ticket fast suite it reached intent macro-F1
  0.941 with 0 schema failures after the decoding fix. The accuracy comparison against qwen3-14b
  as triage (`evals.tco`, 200 test tickets each; the gemma row can reuse the full-suite records
  with `--reuse`) is a batch job awaiting the gateway owner's confirmation.
- **Reasoning (compose), judge:** qwen3-14b, provisionally, pending the judge's Cohen's kappa on the
  owner's 30 labels and the comparison above. Its uncontrollable thinking raises latency and token use.
- **Fallback:** the keyword/TF-IDF triage as a degraded mode when the gateway is down (drafts only, never
  auto), already wired in the agent.

Revisit this page with measured numbers after the comparison run; the dashboard's Cost, latency & TCO
page reads `evals/reports/tco_latest.json`.
