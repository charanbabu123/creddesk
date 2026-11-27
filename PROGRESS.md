# Progress

Current phase: production-readiness pass done (2026-11-27). Status: **staging-ready, not
production-ready** — blocked on two external approvals (gateway batch quota; CredDesk's own
Atlassian account). Start with docs/PROJECT_WALKTHROUGH.md.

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

**Blocked (external)**
- Full suite (500 + 48), TCO (200 × 2), τ_auto on the full dev split, baseline (`evals.attest`
  passes on the fast-suite report only): the gateway owner must confirm quota, concurrency and overnight runs (rule 14). The 500-ticket
  launch was refused by the permission system for that reason.
- Live JSM: the `.env` token is a person's account (writes now refused in code); custom fields
  need a Jira admin's `bootstrap --apply`; `JSM_SERVICE_DESK_ID` lookup 403 (account isn't an
  agent); tunnel not started.
- 2026-11-27: owner rotated `BIFROST_API_KEY` and set `EMBEDDINGS_PROVIDER=bifrost`. New key
  re-verified: probe unchanged, embeddings canary matches, smoke 8/8, all 7 listed models answer.
  `AUTO_REPLY_ENABLED` in `.env` must be a bare `false` (an inline note breaks settings loading).

**Next:** gateway owner's OK → `evals.run --suite full --run --confirm-batch` →
`evals.tco --confirm-batch --reuse bifrost:gemma3-12b=<full-suite records>` →
`evals.calibrate` on dev → baseline → commit the full report (attest). CredDesk account → SETUP_JSM §2–13 →
tunnel profile → the five live scenarios.
