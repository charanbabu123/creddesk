# Retrieval evaluation (Phase 2)

All numbers below come from committed reports in `evals/reports/` and were measured on
2026-11-27 against the real index (`qwen3-embedding:0.6b` through the gateway, 1024 dims). Nothing
here is simulated. The dataset is hand-written for this project and is small, so the intervals are
wide; read the differences between modes with that in mind.

## Setup

| item | value |
|---|---|
| Corpus | 40 active documents → 136 chunks: 20 public help-center pages (crawl scope set by the owner), 4 internal synthetic policies, 16 owner-approved synthetic articles |
| Index generation | `serving-hc1-t350-o15-…`, kb_version 2, chunking `hc1-t350-o15` |
| Dataset | `evals/datasets/retrieval.jsonl`: 40 questions, 20 dev / 20 test, the same 13-category mix in each split; owner-reviewed 2026-11-27 |
| Relevance | expected document, plus a gold span for our own text; public pages judged at document level so no third-party text is committed |
| Retrieval | vector top 50 + keyword top 50 → RRF k=60 → top 6 (top 10 for metrics) |
| Rule | dev for every tuning decision; **test run once**, after tuning (`--final`) |

Answerable questions: 15 per split. The other 5 per split test routing: no-answer, live-data,
identity and injection questions.

## Mode comparison

Wilson 95% intervals on rates; n = 15 answerable questions per split.

**Dev** (`retrieval-dev-20261127T013949`)

| mode | success@1 | success@5 | recall@5 | precision@5 | MRR | nDCG@10 | identifier success@1 | empty | p50 / p95 ms |
|---|---|---|---|---|---|---|---|---|---|
| vector | 0.67 | 1.00 [0.80, 1.00] | 0.900 | 0.307 | 0.822 | 0.744 | 0.67 [0.30, 0.90] | 0.00 | 889 / 1065 |
| keyword | 0.60 | 0.93 [0.70, 0.99] | 0.867 | 0.293 | 0.733 | 0.688 | 1.00 [0.61, 1.00] | 0.10 | 13 / 23 |
| **hybrid** | **0.80** | **1.00 [0.80, 1.00]** | **0.933** | 0.307 | **0.900** | **0.789** | 0.67 [0.30, 0.90] | 0.00 | 893 / 993 |

**Test, held out, run once** (`retrieval-test-20261127T014753`)

| mode | success@1 | success@5 | recall@5 | precision@5 | MRR | nDCG@10 | identifier success@1 | empty | p50 / p95 ms |
|---|---|---|---|---|---|---|---|---|---|
| vector | 0.80 | 1.00 [0.80, 1.00] | 0.967 | 0.293 | **0.900** | 0.766 | 0.83 [0.44, 0.97] | 0.00 | 989 / 1454 |
| keyword | 0.73 | 1.00 [0.80, 1.00] | 0.967 | 0.280 | 0.833 | 0.792 | 1.00 [0.61, 1.00] | 0.00 | 11 / 18 |
| **hybrid** | 0.80 | 1.00 [0.80, 1.00] | 0.967 | 0.293 | 0.883 | **0.800** | 0.83 [0.44, 0.97] | 0.00 | 874 / 1082 |

**Reading the results honestly**
- On dev, hybrid beats both single methods on recall@5 and MRR. On test, all three tie on
  recall@5 at 0.967, a ceiling effect on 15 questions. Vector-only edges hybrid on MRR by 0.017,
  which is inside the ±0.03 noise measured between two identical generations (see the chunk
  grid). Hybrid stays the default for robustness, not for a measured test win:
  - it never returned an empty result;
  - it keeps working, keyword-only, when the embedding endpoint is down;
  - it matched vector-only on misspellings and paraphrases, where keyword-only returned nothing
    (r12) or ranked lower.
- **Exact identifiers** (error codes, acronyms, status names): keyword-only puts the right chunk
  first 100% of the time, but hybrid only 67–83%, because the vector arm sometimes pushes it from
  rank 1 to rank 2. Every one of them was still in the top 5. **Next improvement:**
  identifier-weighted RRF, for example weighting the keyword list ×2 when the query contains a
  detected identifier. It needs to be evaluated on a larger, fresh test set, because this test
  split has already been used once.
- Precision@5 is low by construction: most questions have one or two relevant chunks, so at most
  2 of the 5 slots can be relevant.

## Routing and access control

| metric | dev (hybrid) | test (hybrid) |
|---|---|---|
| Relevance-gate routing accuracy (answer / abstain / tools / refuse / escalate), threshold 0.45 → 0.50 | 0.95 [0.76, 0.99] at 0.45; 1.00 [0.84, 1.00] at 0.50 | 1.00 [0.84, 1.00] |
| Internal chunks returned to external roles, across all modes | 0 | 0 |

Access filtering is enforced in SQL and is additionally covered by 60 parametrized probes in
`tests/db/test_kb_retrieval.py`: internal titles, exact internal text, injection phrasing, an
SQL-like string, and an exact-vector match of an internal chunk. None returned internal content.

## Tuning experiments (dev only)

| experiment | result | decision |
|---|---|---|
| RRF k ∈ {20, 40, 60, 100} | identical metrics (recall@5 0.933, MRR 0.900) | keep k=60 |
| Gate threshold 0.30–0.70 | routing peaks at 0.50 (1.00); 0.45 let the no-answer "dental insurance" question through (top sim 0.477) | 0.50 |
| Query instruction prefix on/off | hybrid recall@5 0.933 vs 0.867; MRR 0.900 vs 0.800 | on |
| Chunk grid {200, 350, 500} × {0, 10, 15}% | recall@5 0.933 in all nine; MRR 0.82–0.93, with 350 joint best; two generations with the identical 350/15% config scored 0.900 and 0.933 (tie ordering), so differences of about 0.03 are noise | keep 350 / 15% |
| Reranker (local cross-encoder, MiniLM-L6) | MRR 0.900 → 0.967 (3 questions up, 1 down); recall unchanged; p50 latency 893 → 2,529 ms | off (behind the flag); revisit with a larger eval set |

Embedding cost: the whole grid needed only 74 new chunk embeddings, thanks to the
content-addressed cache. The first full index used 7,109 tokens against a 9,720 estimate.

## Fixture cases (eval-only generation, never served)

Every case passed its hard requirement: the forbidden documents never appeared and the expected
ones did.
- **Superseded** (v1 → v2): only v2 retrieved.
- **Expired** (`expires_at` in the past): filtered.
- **Not yet effective**: filtered.
- **Injected document**: quarantined at ingest, never indexed.
- **PII-bearing document**: quarantined.
- **Internal-only document**: hidden from a practitioner, visible to an agent.
- **Conflicting pair**: detected as `conflict` (handed to a person).

Two gate outcomes differ from the label: f03 (expired) and f07 (restricted) came out as
`conflict` instead of `abstain`. In this five-document fixture corpus, two neighbouring
documents scored just above the threshold. Both outcomes hand the question to a person without
generating an answer, so they fail safe.

## Not yet measured

- **Answer quality** (`evals/rag_answers.py`): built and unit-tested, NOT RUN, because the
  gateway's chat models have failed since 2026-11-26. It is a gateway batch job and needs the
  owner's go-ahead once chat works. LLM-judge scores are Phase 6 work, after judge calibration.
- **Wider corpus:** results are for a 40-document KB, and the public crawl was kept at 20 pages.
