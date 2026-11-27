# Model comparison and cost (TCO) — v2, 2026-11-27

Both models run on a self-hosted OpenAI-compatible gateway (vLLM) whose GPUs are shared with production
systems. There is no per-token price: cost per ticket is a share of GPU time computed from measured
throughput, plus operations time. Every input marked **assumption** comes from `config/pricing.yaml` and
is editable on the dashboard's Methodology page.

**Status: measured 2026-11-27** (`evals/reports/tco_latest.json`, run `golive-20261127`). The same
200 held-out test tickets (template text) run through the full agent; only `MODEL_TRIAGE` differs.
The gemma3-12b row reuses the full-suite records (identical configuration).

| Triage model | intent macro-F1 | intent | product area | component | persona | request type | sentiment | P0/P1 fact recall | schema-valid | p50 / p95 per ticket | tickets/hour (sequential) | cost per 1,000 tickets (**assumption** inputs) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| qwen3-14b | **0.909** | **0.930** | 0.895 | **0.820** | 0.980 | 0.780 | 0.640 | **17/17** (95% CI 0.82–1.00) | 1.00 | 60.0 s / 129.1 s | 54.8 | $191.90 |
| gemma3-12b (current) | 0.884 | 0.880 | 0.890 | 0.745 | 0.980 | 0.770 | **0.770** | 14/17 (0.59–0.94) | 1.00 | **11.0 s / 90.1 s** | **118.3** | $180.14 |
| TF-IDF + logistic regression | 0.882 | 0.940 | 0.964 | 0.952 | 0.966 | 0.958 | 0.930 | — | — | ~0 | — | $0 GPU |

Read with care:
- **Throughput is indicative.** Sequential-equivalent (sum of per-ticket latencies at concurrency 1;
  2 qwen tickets inflated by a host suspend counted at the mean). The qwen rows ran in the afternoon,
  when the shared gateway was about 2× slower (triage calls ~10 s vs ~4 s in the morning), so the real
  speed gap is smaller than 2.2×. Reasoning (qwen3-14b in both rows) dominates ticket latency.
- **Cost is dominated by the ops assumption** (4 h/month × $85 over 2,000 tickets = $170 per 1,000);
  the GPU share is $21.90 (qwen) vs $10.14 (gemma) per 1,000 at $1.20/GPU-hour (**assumption**).
- **The TF-IDF row is in-distribution**: it is trained on dev template text and scored on test template
  text from the same generator, so it looks strong here and would not transfer to real tickets.
- P0/P1 facts: n = 17, so the intervals overlap; the gemma misses are the "start tomorrow" deadline
  (see PROGRESS.md).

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

## Recommendation (measured, 2026-11-27)

- **Triage:** qwen3-14b is more accurate where it matters (intent F1 +0.025, component +0.075,
  P0/P1 facts 17/17 vs 14/17) at about 2× the triage latency and ~$12 more GPU share per 1,000
  tickets (assumption inputs). Recommendation: **switch `MODEL_TRIAGE` to qwen3-14b** once the
  gateway owner agrees to the extra load, then re-run the full suite; until then keep gemma3-12b and
  add the deterministic deadline backstop, which targets gemma's P0/P1 misses directly. Not switched
  in this pass: it is a model-role change on a shared gateway.
- **Reasoning (compose), judge:** qwen3-14b, pending the judge's Cohen's kappa on the owner's 30
  labels. Its uncontrollable thinking raises latency and token use.
- **Fallback:** the keyword/TF-IDF triage as a degraded mode when the gateway is down (drafts only,
  never auto), already wired in the agent.

Revisit this page with measured numbers after the comparison run; the dashboard's Cost, latency & TCO
page reads `evals/reports/tco_latest.json`.
