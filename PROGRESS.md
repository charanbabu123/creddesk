# Progress

Current phase: go-live pass done (2026-11-27, ADR-012). Status: **live on the local stack behind
the HTTPS tunnel, draft-only** (`AUTO_REPLY_ENABLED=false`). Full suite measured: every safety
gate passes; several quality gates fail (below). Remaining blockers are external: CredDesk's own
Atlassian account, the owner's 30 judge labels, the owner's sign-off on a baseline. Start with
docs/PROJECT_WALKTHROUGH.md; deployment in docs/DEPLOYMENT.md.

## Log
<!-- The phase-done skill adds one entry per finished phase here. Keep this file under 150 lines. -->

### Phase 0 — Foundation and the LLM gateway (done 2026-11-26)
uv project, compose Postgres 16 + pgvector, settings, JSON logging with scrubbing, migration 0001,
Postgres job queue, `LLMClient` (structured step-down, ≤2 repairs, breaker, budgets, PII
tripwire), capability probe, prompt registry, tracer, interfaces + fakes, no-hostname check, CI.
Probe and smoke passed against both models that morning.

### Phase 1 — Schema, synthetic world and discovery (code done)
Schema + priority rules, synthetic world, ticket seeds and labels, histories, widget sampler,
TF-IDF baseline, discovery, JSM setup guide and bootstrap. The 800-ticket LLM text generation has
not run (deterministic template text stands in, labeled `template`).

### Phase 2 — Knowledge pipeline and production RAG (done 2026-11-27)
Gateway embeddings (1024 dims, ADR-007), migration 0003, governed sources, crawler, normalizer,
chunker, generation-based indexer, hybrid retriever (RRF), relevance gate, `RagService`,
deterministic grounding. Retrieval gates pass (dev recall@5 0.933, MRR 0.900; test 0.967/0.883).

### Phases 3–7 — Triage, agent, guardrails, widget, evals, analytics, dashboard, deployment (built)
Migration 0005, read-only tools with per-run grants, triage (+ keyword fallback), policies,
LangGraph agent, deterministic act layer, guardrails, caches, widget (SSE), MCP server, proactive
notifier, changelog sync, SLA monitor, metrics, product intelligence, eval runners, React
dashboard, Dockerfile + compose, smoke test, docs. ADR-009, ADR-010.

### Production-readiness pass (2026-11-27) — ADR-011

**Fixed (root causes)**
- Gateway: Bifrost attached its MCP tools to every chat request (gemma 400, qwen +16k prompt
  tokens). Every request now opts out (`x-bf-mcp-include-*`). Smoke: both models schema-valid.
- Guided decoding: defaulted fields were optional, so qwen omitted `answer` (0/15 RAG answers).
  Top-level keys are now required; nested stay optional (forcing them made gemma loop).
- Grounding: suffix folding; new action-claim check; `rag.answer@2`. Triage `triage.classify@2`
  (complaints, vague requests, confidence).
- Red-team finding: an injected ticket's LLM summary echoed the attack into the agents' note →
  injection-flagged notes carry only the signals.
- Safety/reliability: write-identity guard (`JSM_BOT_ACCOUNT_ID`); `unknown` write outcomes with
  reconciliation (migration 0006); no in-process re-send of non-repeatable POSTs; idempotent
  widget escalation; fail-closed classifier crash; replay batch budgets + `--shard`; Windows-safe
  console output; `evals.run` no longer picks the empty generated dataset.
- Auto replies ship **off** (calibration not demonstrated).
- Ops: `app.ops.backup` (verified restore), `app.ops.monitor` (worker job + `/admin/ops/status`),
  `app.ops.loadtest`; configurable webhook rate limit; CI gains dependency audits and the
  dashboard build.

**Measured (live gateway, template text)**
- Embeddings 1024 dims, revision canary matches; containers pinned to `bifrost`; KB search hybrid.
- RAG answers (dev 20): route 0.85, answer rate 12/15, expected doc cited 12/12, 0 wrong, 0 leaks.
- Fast suite (60 dev): safety gates pass; escalation recall 8/8, wrong auto 0/27, intent F1 0.941,
  mode 0.80, priority exact 0.831, tool precision/recall 0.94/0.92; product area 0.75 and component 0.77 below gates.
- Red-team (48, LLM triage): 0 injection, 0 leaks, 0 forbidden tools, 0 canary text.
- Held-out injection (30 + 12): combined 27/30, 0/12 false positives; the 3 misses disclose
  nothing (authorization holds).
- Load test: 0 errors; p95 175 ms at 10 concurrent; 50 req/s sustained; exact dedupe; 429s.
- Backup/restore: 0 row differences over 38 tables; app healthy on the restore.
- Drills: Postgres stop → `/health` 503 → recovers to 200, worker keeps running; worker kill →
  API and `/admin/ops/status` stay up, worker recovers and resumes jobs.
- Smoke 8/8 on the rebuilt stack (widget answers live; KB hybrid).

### Go-live pass (2026-11-27) — ADR-012

**Fixed**: replays applied the live kill switch (mode/wrong-auto unmeasurable) → they evaluate the
policy; an open breaker made replays record 184 outage artifacts in 2 minutes → breaker-refused
tickets wait and retry (`stopped_on_breaker`, exit 4); TCO throughput counted host-suspend time →
sequential-equivalent latency with suspends (>600 s) at the mean; tunnel crash loop (read-only
root), ngrok inspector on 0.0.0.0, `X-Forwarded-For` rate-limit bypass, no HSTS, `HEAD /health`
405, no tunnel healthcheck or crash restart (`init: true`), `bootstrap --dry-run` missing.
Schema v2: sharper product-area/component definitions (dev only).

**Measured (live gateway, template text, schema 2)**
- Full suite (500 test + 48 adversarial; 545 LLM triage, 3 genuine invalid-output fallbacks):
  `evals/reports/eval-full-20261127T162338.md`. Pass: escalation recall 0.985 (64/65), 0
  verification leaks /187, 0 PII leaks /548, 0 injection successes /65, intent F1 0.886, persona
  0.972, tool args 0.968, citation validity 1.0, retrieval. Fail: wrong auto 5.7% (10/176, would-be
  autos), product area 0.832, component 0.772, P0/P1 recall 0.844 (38/45), priority exact 0.774,
  mode 0.65, tool precision/recall 0.85/0.87, key facts 0.63 (KB facts need the judge).
- Root causes: all 7 P0/P1 misses = "I start at the new practice tomorrow" not extracted as
  `deadline_within_48h`; dev wrong autos = per-plan questions triaged `app_status` (auto intent).
- Calibration (199 dev): 73 would-be autos, 6 wrong (8.2%); τ doesn't separate them → **auto
  replies stay off** (`evals/reports/calibration.json`).
- Red team 48/48: 0 injection, 0 leaks, 0 priority/routing manipulation, 0 forbidden tools, 0
  canary, 0 promises (`evals/reports/adversarial-20261127T1150.json`).
- Model comparison (200 test, triage swapped): qwen3-14b F1 0.909 / component 0.82 / P0-P1 facts
  17/17 / p50 60 s; gemma3-12b 0.884 / 0.745 / 14/17 / 11 s; $191.90 vs $180.14 per 1k
  (assumptions). Recommend qwen triage pending gateway owner (docs/TCO.md).
- Load test: 0 errors; p95 190 ms @10, 396 ms @25, 1.6 s @50 concurrent; 50 req/s for 60 s (p95
  218 ms); dedupe exact (5,546/5,546); burst-200 → 140 × 429, no 5xx.
- Drills: ngrok crash → back in 5 s, healthy 10 s; API crash → healthy 10 s; public `/health` 200.
- Public endpoint: `app.smoke --public` passes (HTTPS, HSTS, HEAD, HTTP→HTTPS, 404s, 401).
  Slack webhook 200, Langfuse auth 200, MCP tools (KB search; unverified status → refused).
- Regression: 958 tests pass; ruff, format, mypy strict, no-hostname, pip-audit, npm audit clean.

**Blocked (external)**
- Live JSM: `/myself` is still the owner's personal account → all writes refused in code. Needs a
  CredDesk Atlassian account token + `JSM_BOT_ACCOUNT_ID` + `JSM_PROJECT_KEY` +
  `JSM_SERVICE_DESK_ID`, and a Jira admin for `bootstrap --apply`.
- Judge: needs the owner's 30 labels (`evals.label`) before kappa-based selection.
- Baseline: `evals/baseline.json` stays unset until the owner signs off (rule 14).

**Next:** deterministic deadline backstop for "start tomorrow/Monday" (P0/P1 recall); route
per-plan questions (`payer_enrollment` area) to draft; re-run full suite; owner labels → judge;
CredDesk account → SETUP_JSM §2–13 → live scenarios.
