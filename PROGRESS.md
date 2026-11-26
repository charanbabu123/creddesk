# Progress

Current phase: Phase 1 — Schema, synthetic world and discovery (not started)

## Log
<!-- The phase-done skill adds one entry per finished phase here. Keep this file under 150 lines. -->

### Phase 0 — Foundation and the LLM gateway (done 2026-11-26)

**Built**
- uv project (Python 3.12, `uv.lock`), ruff, mypy strict on `app/`, pytest (`db` and `live` markers);
  compose Postgres 16 + pgvector (`0.8.7-pg16`) on loopback IPv4 and IPv6.
- `Settings` for every SPEC §28 variable (tested against `.env.example` and SPEC both ways); JSON
  logging with `ticket_key`/`trace_id`; gateway host/secret scrubbing; FastAPI factory + `/health`.
- Migration 0001 (7 infra tables, additive columns per ADR-006); Postgres job queue (SKIP LOCKED,
  backoff + jitter, 5 attempts, dead letter, stale-lock reaping), worker CLI, idempotent `run_once`.
- `LLMClient`: json_schema → json_object → prompt step-down, ≤2 repair retries then fail closed,
  native tools → JSON actions, think stripping, thread + advisory-lock limiter, retry with
  Retry-After, circuit breaker, daily/batch budgets on the `llm_calls` ledger, one row per call.
- Capability probe + smoke commands; versioned prompt registry with `prompts.lock.json`.
- Tracer: Postgres always; Langfuse export over OTLP/HTTP (legacy ingestion API is sunset) for
  live/demo runs only, under the monthly unit cap. Embedder/JSM/Jira/CRM/Slack interfaces + fakes.
- No-hostname check (allowlist + exact gateway match) as CLI and test; CI workflow (no gateway).

**Acceptance**
- Clean checkout → `docker compose up -d`, `alembic upgrade head`, `pytest -q`: **pass** (fresh
  clone without `.env`: 175 passed at the time; now 178).
- Probe against both models → `docs/PROVIDER_CAPABILITIES.md` with modes, thinking, streaming, max
  context, p50 and throughput at c=1/c=2: **pass** — the two output files await the owner's review
  before they are committed.
- Smoke: schema-valid object from each model via `LLMClient.structured`: **pass**.
- 50 jobs, 2 workers, each ran exactly once: **pass**. Hostname in no committed file: **pass**.
- `verify` skill: **pass** (evals and dashboard steps not applicable yet).

**Metrics (measured on the shared gateway, 2026-11-26; not simulated)**
- gemma3-12b: p50 3.0 s (200-token answers), ~58 tok/s at c=1, ~109 tok/s aggregate at c=2.
- qwen3-14b: p50 9.2 s at c=1, ~56 tok/s; c=2 gives no aggregate gain (upstream serializes).
- Probe runs used 14.6k + 15.2k tokens; diagnostics ~3k; smoke ~0.6k (all synthetic prompts).

**Known issues / open items**
- Max context is not exposed by `/v1/models` for either model: ask the gateway owner, then set
  `max_context_override` in `config/model_capabilities.yaml`.
- qwen3-14b: thinking can't be turned off (`chat_template_kwargs` and `/no_think` have no effect),
  `max_tokens` is ignored, and usage omits reasoning under `response_format` (the ledger now
  charges a text-length estimate). Ask the owner whether that provider forwards these params.
- gemma3-12b has no tool-call parser on its vLLM instance → JSON-action protocol (expected).
- `llm_calls.resolved_model` holds the gateway's provider-prefixed name; it reaches Langfuse spans
  for live/demo runs. Decide in Phase 4 whether to hide the prefix there too.

**Next:** Phase 1 — before starting, put 5 addresses in `DEMO_EMAILS` (4 practitioners, 1 admin)
and keep a 6th for CredDesk's Atlassian account; then plan Phase 1 (SPEC §3, §4, §5, §7, §8).
