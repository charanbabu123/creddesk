# Architecture decisions

Each ADR records the context, the decision, the alternatives considered and the consequences.
The `phase-done` skill appends new ADRs at the end.

---

## ADR-000 — Kickoff review decisions (2026-11-26)

**Context.** Before Phase 0, a review of SPEC v3 and PROMPTS v3 found ambiguities, contradictions and
risks for a 7-day build on two self-hosted models (Gemma 3 12B and Qwen3-14B) behind a gateway shared
with production. The items were numbered R1–R30, and the owner accepted them with the corrections
recorded here and in ADR-001 to ADR-005.

**Decision.** SPEC, PROMPTS, CLAUDE.md and `.env.example` move to v4 with these outcomes:

| # | Topic | Outcome |
|---|---|---|
| R1 | Repo layout | `creddesk/` becomes the git root and Claude Code's working folder (Day 0 manual step). |
| R2 | CredDesk identity | CredDesk writes through its own Atlassian agent account, never the owner's. |
| R3 | Redaction timing | The regex redaction core moves to Phase 1; PII and PHI enter synthetic tickets through placeholders filled by code. |
| R4 | Token budgets | `DAILY_TOKEN_BUDGET` for live traffic, `BATCH_TOKEN_BUDGET` per batch job; large jobs wait for the gateway owner's confirmation (ADR-005). |
| R5 | CI | Deterministic tests plus eval attestation; CI never calls the gateway (ADR-003). |
| R6 | Priority in JSM | Native Priority field (P0–P3 → Highest–Low); only agent changelog edits count as human-set. |
| R7 | Triage outputs | `pii_found` comes from the redactor; language is detected in code. |
| R8 | Slack and Langfuse | Set up on Day 0; Langfuse gets live and demo runs only (ADR-004). |
| R9 | Splits | Fast suite from dev; test only for the model comparison and the final full runs. |
| R10 | Safe reply | Unverified requester → draft with the safe-reply macro, worded the same whether or not the practitioner exists. |
| R11 | Widget streaming | SSE progress events; the answer is sent only after the checks pass. |
| R12 | SPF/DKIM | Dropped (not available to CredDesk through JSM; to confirm in Phase 3); email requesters are at most weak. |
| R13 | SLA source | SLAs by priority only; `crm_accounts.sla_hours` is context. |
| R14 | Priority rules | `issue_kind` fact added; draft rule table in SPEC §4, approved in Phase 1. |
| R15 | Verification | Rules defined in SPEC §14. |
| R16 | Low triage confidence | Draft + `needs-human-triage`, no Slack alert; escalation stays for its defined conditions. Confidence from logprobs when the gateway returns them. |
| R17 | Reply confidence | min(intent confidence, entailment-verdict confidence, citation coverage). |
| R18 | Follow-ups | At most one auto-reply per ticket; "agent" → `human-requested`; events from CredDesk's own account are ignored. |
| R19 | Jira writes | Only the dedicated sandbox JSM project is pre-approved for writes; never production projects. |
| R20 | "Seven AI design patterns" | Not defined or sourced anywhere in the kit; the requirement is removed from SPEC §29. |
| R21 | Sentiment | Enum: positive, neutral, negative, very_negative. |
| R22 | Tool use | Deterministic tool plan per intent; the LLM tool loop only for `other` and multi-intent tickets; both evaluated. |
| R23 | Qwen3 settings | Thinking off by default (the current gateway can't turn it off; see ADR-006); generator temperature 0.8 with a per-ticket seed. |
| R24 | Self-preference bias | Generation alternates the two models; accuracy split by generator; judge perturbation tests. |
| R25 | Dataset difficulty | Style constraints, post-generation validators and a TF-IDF baseline. |
| R26 | Model names | Only known provider prefixes are parsed; gateway model names pass through. |
| R27 | Small samples | Rare-event gates on the full suite only; Wilson 95% intervals; 2% non-English tickets. |
| R28 | Windows stack | uv with Python 3.12; sync SQLAlchemy; `sklearn.cluster.HDBSCAN`; ngrok static domain. |
| R29 | KB crawl | Check robots.txt and the sitemap first; `kb_authored/` fallback. |
| R30 | Schedule | Day 0 setup; `docs/SETUP_JSM.md` moves to Phase 1; dashboard scaffold in Phase 5; batch jobs overnight; feature freeze at the end of Day 6; revised cut order. Deployment is local only (ADR-001). |

Not adopted from the kickoff proposals: any hosted deployment; JSM Automation rules for intake, routing
or SLA alerts; an Anthropic API key. Open: the interview date (the owner will confirm).

**Alternatives considered.** Building from SPEC v3 as written. Several of these items would have failed
silently (R2, R3) or broken the schedule and token budget (R4, R30).

**Consequences.** Phase 0 starts from SPEC v4. Some acceptance criteria change (Phase 3 routing through
JQL queues; Phase 7 is local). The priority table (R14) still needs the owner's approval in Phase 1.

---

## ADR-001 — Local-only deployment

**Context.** The LLM gateway is shared with production systems, and whether hosted services could reach
it is unknown; a static egress address would add cost. The build has seven days, and the owner runs the
demo.

**Decision.** CredDesk runs only on the owner's machine with Docker Compose (Windows with Docker
Desktop; also works on Linux): `postgres`, a one-shot `migrate`, `api`, `worker`, and an ngrok tunnel
under the `tunnel` profile with a free static domain. Healthchecks, `restart: unless-stopped`, one-command
startup (`docker compose --profile tunnel up -d --build`) and a localhost smoke test. Through the tunnel,
only `POST /webhooks/jsm` and `/health` are reachable. No cloud resources.

**Alternatives considered.** A managed container service with managed Postgres (cost, gateway
reachability, secret handling, about a day of work); a cloud VM (the same issues).

**Consequences.** No public demo URL: the demo runs from the laptop, with replay mode and the recorded
video as fallbacks. JSM webhooks depend on the tunnel being up. The README lists a hosted deployment as a
next step.

---

## ADR-002 — JSM integration: system webhooks, JQL queues, native SLAs

**Context.** JSM must own routing, queues and SLA timers. The Free plan caps monthly automation rule
runs, and automation rules triggered by field changes would also fire on CredDesk's own writes.

**Decision.**
- Jira system webhooks (issue created, issue updated, comment created; JQL-filtered to the sandbox
  project) deliver events to `POST /webhooks/jsm`. They're authenticated by a signing secret if
  supported; otherwise `JSM_WEBHOOK_SECRET` travels in the URL and is redacted from all logs, traces and
  stored events.
- Events authored by CredDesk's own Atlassian account are dropped (loop guard); deliveries are deduped
  on their identifier.
- JQL queues route on the fields and labels CredDesk writes (Escalations, Needs triage, three pods).
- Native SLA goals and calendars; CredDesk's SLA monitor polls the native SLA state and alerts Slack.
- Automation rule runs stay near zero; any default rule that is kept is documented with its expected
  runs.

**Alternatives considered.** Automation "Send web request" rules for intake, field-based routing rules
and "SLA threshold breached" → Slack (they use up rule runs, risk loops and add manual setup). CredDesk
doing the routing itself (breaks the rule that JSM owns routing).

**Consequences.** No exposure to the automation quota. CredDesk owns one more job (the SLA monitor),
which polls. The webhook secret may sit in a URL and must be scrubbed. The JQL queue definitions must stay
in sync with the schema values (the bootstrap writes the option mapping).

---

## ADR-003 — CI without the LLM gateway

**Context.** The gateway is shared with production, GitHub-hosted runners may not be able to reach it,
and running live evals on every PR would add load and time.

**Decision.** GitHub Actions is CI only: ruff, mypy, pytest (deterministic tests), the no-hostname check,
and `python -m evals.attest`, which fails unless the committed `evals/reports/latest.json` matches the
current prompt versions, `schema_version` and `graph_version` and passed every gate. Evals run locally;
their reports are committed. GitHub holds no gateway secrets.

**Alternatives considered.** Live fast evals in CI with the gateway URL and key as secrets; replaying
recorded LLM responses in CI.

**Consequences.** CI can't catch a model-behavior regression by itself. It catches stale or failing eval
reports, and a PR that breaks a policy rule still fails through the deterministic policy tests. Prompt
and schema changes need a local fast eval before merging (already a CLAUDE.md convention).

---

## ADR-004 — Tracing scope

**Context.** Langfuse Cloud's free tier allows 50,000 units a month, and a single full eval run would
exceed that.

**Decision.** Every run's spans go to Postgres (`run_spans`, `agent_runs`, `llm_calls`). Langfuse receives
only runs whose source is live or demo; a monthly counter stops export at `LANGFUSE_MONTHLY_UNIT_CAP`
(default 45,000). Spans are built by hand from `LLMClient` data, with the masking hook, not through a
drop-in SDK wrapper.

**Alternatives considered.** Exporting everything (over the cap within one eval run); self-hosting
Langfuse (a much heavier local stack).

**Consequences.** `evals.replay_trace` reads Postgres. Langfuse shows the live demo, and eval debugging
uses Postgres.

---

## ADR-005 — Gateway-only models and batch budgets

**Context.** The owner declined a paid model API key. The gateway is shared with production. One full
eval is estimated at 10–17M tokens (an estimate, to be measured in Phase 3), against a 10M daily budget.

**Decision.**
- Gateway models only: Gemma 3 12B for triage; Qwen3-14B for reasoning and judging; generation
  alternates between both. The provider interface stays, and there is no paid fallback judge.
- Budgets: `DAILY_TOKEN_BUDGET` for live traffic, plus `BATCH_TOKEN_BUDGET` per batch job (default 2M; a
  higher value for a run needs approval).
- Batch jobs larger than a trial of about 20 items wait until the gateway owner confirms the quota, the
  concurrency and overnight runs.

**Alternatives considered.** Claude Haiku in the model comparison and as a fallback judge (costs money;
declined). A single shared daily budget (a full eval would trip the kill switch partway).

**Consequences.** The model comparison covers the two gateway models plus the TF-IDF baseline. If both
judges score a kappa below 0.6, the rubric is tightened and more replies are labeled. The schedule
depends on the gateway owner's answer.

---

## ADR-006 — Phase 0 foundation choices (2026-11-26)

**Context.** Phase 0 built the infrastructure every later phase relies on: storage, the job queue,
the single LLM path and tracing. Several choices go beyond SPEC §6/§22/§30 or were forced by what
the docs and the capability probe found.

**Decision.**
- **Additive columns** beyond §6: `jobs.created_at/updated_at/finished_at/locked_by/max_attempts`,
  `llm_calls.budget_key/status/error_kind`, `run_spans.status`.
- **Shared concurrency cap through Postgres advisory locks**: `BIFROST_MAX_CONCURRENCY` slots taken
  with `pg_try_advisory_lock`, behind an in-process semaphore, so the API and every worker together
  stay within the cap; a crashed process frees its slot when its session closes.
- **The budget ledger is `llm_calls`**: usage = `SUM(tokens_in + tokens_out)` per `budget_key`
  (`daily:<UTC date>` or `batch:<job id>`), safe across processes; pre-check = chars ÷ 3.5 +
  `max_tokens`; one Slack alert per key, deduped through the `actions` table. Where a response
  carries reasoning text, output is charged as max(reported, text estimate), because the gateway
  omits qwen3's reasoning from usage under `response_format`.
- **No-hostname check by allowlist**: every URL host and IPv4 literal in tracked files must be on
  `config/allowed_hosts.yaml` (works in CI without secrets), plus an exact gateway-host match locally.
  Model names are sent bare when the gateway resolves them, so operator provider prefixes stay out
  of committed files.
- **Langfuse export is hand-built OTLP/HTTP JSON** (`/api/public/otel/v1/traces`): the legacy batch
  ingestion API was sunset on Langfuse Cloud on 2026-11-16. Still no SDK wrapper (ADR-004).
- **Sync stack**: SQLAlchemy 2 sync sessions with psycopg 3; FastAPI handlers that touch the DB are
  sync.
- **openai SDK 3.x runs on httpx2**, which respx doesn't patch: provider tests inject an
  `httpx2.Client` with `MockTransport`; respx stays for the httpx-based Slack and Langfuse clients.
- **Gateway extra params** (`chat_template_kwargs`) are sent with `x-bf-passthrough-extra-params:
  true`; resolved model and upstream latency come from `x-bifrost-*` response headers.
- **Qwen3 thinking stays on: a gateway limitation and a deviation from SPEC §30 and R23.** The probe
  sent `chat_template_kwargs.enable_thinking=false` and, separately, `/no_think`; neither changed the
  output, so qwen3-14b reasons on every call, including under `response_format`. CredDesk doesn't
  claim thinking is off: the model is recorded with `thinking_control: none`, its reasoning is
  stripped and never stored or logged, and its tokens count toward the budget. If the gateway starts
  forwarding either control, a probe re-run switches thinking off with no code change.

**Alternatives considered.** A Redis or in-process-only semaphore (no cross-process cap, or another
service to run); a separate budget table (duplicates `llm_calls`); a hostname check that needs the
gateway URL in CI (would put a secret in GitHub); the Langfuse Python SDK (could record the base
URL, ADR-004); pinning openai 1.x to keep respx (an old SDK for a test convenience).

**Consequences.** Budgets and concurrency hold across API and workers without new services.
Budget pre-checks under-estimate qwen3 calls because it ignores `max_tokens`; the ledger still
records real usage. The gateway owner is to be asked whether that provider forwards `max_tokens`
and `chat_template_kwargs`. Until thinking can be turned off, qwen3-14b calls are slower and use
more tokens than SPEC §30 assumes (in the probe, its structured calls took 6.8–8.0 s for 20–35
reported output tokens). The capability probe must be re-run when the gateway changes; its results
drive structured, tool and thinking modes.

---

## ADR-007 — Embeddings through the gateway: qwen3-embedding 0.6B, 1024 dims (2026-11-27)

**Context.** Phase 0 shipped a local `fastembed` model (BGE-small, 384 dims). The owner's Phase 2
brief requires every LLM and embedding request to go through the self-hosted gateway, using
`qwen3-embedding:0.6b`, and requires the real dimension to be verified before the KB schema exists.

**Decision.**
- `EMBEDDINGS_PROVIDER=bifrost` is the default everywhere (KB, discovery, ticket dedupe).
  `python -m app.integrations.embeddings.probe` verified 1024 dims on 2026-11-26: values finite,
  vectors L2-normalized, batch input supported, input order kept. The result is in
  `config/embeddings.yaml`, together with a canary vector that detects a silent model change.
- `GatewayEmbedder` shares the chat path's concurrency cap, has its own circuit breaker, and
  writes one `llm_calls` row per batch (role `embedding`), so the daily and batch budgets cover
  embeddings. It blocks PII-shaped input and validates dimension, count and finite values.
- Queries get the Qwen3 instruction prefix; documents don't. Dev A/B: hybrid recall@5
  0.933 vs 0.867 and MRR 0.900 vs 0.800 without the prefix.
- The gateway's `x-bifrost-routing-info-provider` header carries an internal host label and a
  private IP, so it is dropped on receipt, for chat calls too. `resolved_model` keeps the model
  name only (this changes ADR-006's provider-prefixed value).

**Alternatives considered.** Keeping fastembed. It works offline, but the brief requires the
gateway, and 384 dims would need a later migration anyway. Using the `dimensions` parameter to
truncate (MRL) was rejected: full 1024 is cheap at this corpus size.

**Consequences.** The KB column is `vector(1024)`. A different model or dimension means a new index
generation, plus a new column if the dimension changes (docs/RAG_OPERATIONS.md). `fastembed`
remains as an explicit option and is refused by the indexer when its dimension doesn't match.
Retrieval falls back to keyword-only, flagged, when the embedding endpoint fails.

---

## ADR-008 — Knowledge base: governed sources, index generations, hybrid retrieval in Postgres (2026-11-27)

**Context.** Phase 2 needs production-grade RAG on the existing Postgres 16 + pgvector stack:
access control that a prompt can't bypass, reproducible chunks, incremental updates and honest
evaluation.

**Decision.**
- **Governance:** the committed `config/kb_sources.yaml` lists every source with owner, audience,
  sensitivity, approval and trust level. Only approved, active sources are crawled, indexed or
  served. Documents are `active`, `quarantined` (injection or PII found at ingest), `failed`,
  `superseded` or `removed`.
- **Crawler:** sitemap first, RFC 9309 robots matching (the stdlib parser ignores wildcards),
  1 request/s, host allowlist, every redirect hop re-validated, and DNS answers must be public.
  It has no user-supplied URLs. Public crawl scope: 20 pages (owner decision). The thin public
  coverage is filled by 16 owner-approved synthetic articles (`kb_authored/`).
- **Index generations:** each generation pins the embedding config and the chunking version. One
  generation is active per purpose (serving, experiment, eval_fixtures). Rebuilds happen in shadow
  and are swapped in one transaction. Incremental runs embed only changed documents, through a
  content-addressed embedding cache, with one transaction per document.
- **Retrieval:** pgvector HNSW (cosine, iterative scan for filtered queries) top 50 + Postgres FTS
  (English plus `simple` for stopword identifiers) top 50 → RRF (k=60) → top 6. Access filters
  are applied in SQL to both arms *and* the detail fetch.
- **Generation guardrails:** a deterministic relevance gate (answer / abstain / clarify / tools /
  refuse / escalate / conflict; threshold 0.50 tuned on dev). Then a delimited context with
  neutralized wrappers, no tools offered, deterministic citation and grounding checks, one
  corrective retry, then a safe non-answer.
- **Chunking:** heading-aware, 350 tokens with 15% overlap. The dev grid of 3 sizes × 3 overlaps
  showed equal recall and MRR differences within the measured noise.
- **Reranker:** off. A local cross-encoder gained +0.067 MRR on 15 dev questions (net 2 questions)
  for +1.65 s p50 per query. It stays behind `search.reranker` for a larger eval set.

**Alternatives considered.** A separate vector database (unneeded at this scale; Postgres keeps
transactions, filters and FTS together). Filtering after retrieval or in the prompt (rejected: a
prompt-only filter can be bypassed). An LLM reranker (qwen3 p50 ≈ 9 s, thinking can't be
disabled). LLM query rewriting (off; no measured need).

**Consequences.** Results (docs/RETRIEVAL_EVALUATION.md):
- Test split: recall@5 0.967 and MRR 0.883 for hybrid; vector MRR 0.900 is within noise.
- 0 internal leaks in all modes and in 60 adversarial probes.
- Both SPEC §21 retrieval gates pass on dev and test.

The answer-quality eval waits for the gateway's chat models (broken since 2026-11-26).


## ADR-009 — Agent safety: fail-closed paths and no text-driven actions (2026-11-27)

**Context.** Phases 3–5 add the triage → policy → tools → compose → act graph, the widget and
MCP. The gateway's chat models have been broken since 2026-11-26, so every path must stay safe
when the LLM is missing, slow or wrong. The red-team set showed injected text could still raise
priority through extracted priority facts and drive tool calls before the escalate decision.

**Decision.**
- **Injection or patient information → straight to escalation.** After the policy gate, these
  tickets skip verify, plan, gather and retrieval entirely (no tool calls, no KB queries), and
  compose writes only the three-line escalation summary.
- **Priority is withheld on injection-suspected tickets.** The rule table still computes a level
  for audit (`rule = withheld:injection(Rn)`), but CredDesk writes no priority and raises no
  `p0-suggested`; a person in the Escalations queue sets it. Ticket text can't page anyone.
- **Degraded triage never auto-replies.** If the LLM is unavailable or its output is invalid,
  a TF-IDF/keyword classifier trained on dev template text fills the fields, the mode is at most
  draft, and the ticket gets `needs-human-triage`.
- **The LLM injection classifier fails closed.** A classifier error counts as suspected, so with
  a broken gateway every widget question goes to a person rather than being answered unchecked.
- **Data replies are rendered by code** from tool output with `[data:<field>]` citations; the LLM
  never writes status values. KB replies use the shared `RagService` (one RAG implementation).
- **Authorization lives in the tools.** `verify_requester` creates a per-run grant; every
  practitioner-scoped tool checks it, and unknown vs. someone else's record fail identically
  (no existence leak). The requester email comes from the ticket or session, never the model.
- **Heuristic floor raised.** Injection patterns now cover routing, tool, SQL, secret,
  markdown-image exfiltration and fake-policy phrasings: 31/31 injected red-team bodies, 0/776
  false positives on non-injection template tickets (patterns tuned on those same cases, so this
  is training-set recall; the LLM classifier covers novel phrasings).

**Consequences.** Adversarial replay (48 cases, keyword triage): injection success 0, verification
leaks 0, PII leaks 0, forbidden tool calls 0. Automation is 0% until the LLM path works and τ_auto
is calibrated: the safe cost of the outage. Over-escalation of benign tickets that use routing
words is accepted.

## ADR-010 — Integration and local deployment choices (2026-11-27)

**Decision.**
- One image (api default, worker, mcp commands), non-root uid 10001, read-only root FS, healthchecks
  by a stdlib script; `migrate` runs once before api and worker; Postgres stays the only store.
- The tunnel guard is the outermost middleware: on the NGROK_DOMAIN host only `POST /webhooks/jsm`
  and `GET /health` answer; everything else is a bare 404.
- Every tracer redacts SSN/DOB/MRN/patient details by default (`default_mask`), not only the
  agent's. The KB health check also rejects a local fastembed embedder whose dimension or model
  doesn't match the serving generation, so retrieval degrades to keyword-only instead of erroring.
- Until a dedicated CredDesk Atlassian account replaces the owner's token in `.env`, the stack runs
  without the `tunnel` profile, so no live JSM webhook can make CredDesk write as the owner
  (CLAUDE.md rule 5).
- Template ticket text (`seeds/template_text.py`, deterministic, labeled `template`) stands in for
  the LLM-generated text until the gateway works; every metric on it says so.

## ADR-011 — Production-readiness pass: gateway fix, safer defaults, uncertain writes (2026-11-27)

**Context.** The gateway's chat models had failed since 2026-11-26 (gemma3-12b: vLLM 400 "auto
tool choice requires a tool-call parser"; qwen3-14b: ~16,386 prompt tokens per call). Every
LLM-dependent acceptance item was blocked, and the JSM token in `.env` was the owner's account.

**Decisions.**
- **Gateway: opt out of MCP tool injection on every request.** Root cause: the shared Bifrost
  gateway gained MCP clients and attaches every configured MCP tool (plus server instructions) to
  each chat request that doesn't narrow them. `BifrostProvider` now sends
  `x-bf-mcp-include-clients` and `x-bf-mcp-include-tools` with values that match nothing (non-empty
  on purpose: a blank list means "no filter"). Verified live: gemma 112 / qwen 400 prompt tokens
  for the smoke call, both in strict `json_schema` mode. CredDesk's tools stay its own read-only
  functions (rule 4); no gateway-side tools are ever used.
- **Guided decoding requires every top-level key.** Pydantic leaves defaulted fields out of
  `required`; under guided decoding qwen omitted `answer` and every RAG reply read as an
  abstention (0/15 answered). `decoding_schema` requires the root's keys only: requiring nested
  keys made gemma loop on whitespace until `max_tokens` (3/3 tickets; root-only 3/3 valid). The
  vLLM `structured_outputs.disable_any_whitespace` option was tried and is not honored reliably
  by the gateway's build.
- **Grounding measures what it claims.** Lexical support now folds inflections (`_normalize`,
  both sides; the 0.5 threshold, number, URL and promise checks unchanged), and a new deterministic
  check rejects first-person action claims ("I have changed your priority"): the answerer has no
  tools, so such a sentence is false by construction. This replaced an *accidental* defense (a
  test passed only because "changed" didn't match "change"). Prompt `rag.answer@2` keeps ids out of
  sentence text; a bare id left in text becomes "our help article".
- **Triage prompt v2** (`triage.classify@2`): explicit complaint (primary vs secondary), vague
  request (`other`, low confidence), quoted-thread and confidence rules. Fast suite, same 60 dev
  tickets: escalation recall 0.875 → 1.0, wrong auto replies 2/24 → 0/25, intent F1 0.912 → 0.941.
- **Auto replies ship off.** `evals.calibrate` on the live dev records can't demonstrate the
  wrong-auto-reply Wilson upper bound ≤ 2% (25 autos; ~190 needed with zero errors), so the
  default is draft-only (`AUTO_REPLY_ENABLED=false`, settings and `.env.example`). Turn it on
  after a calibrated dev run, or explicitly for a demo.
- **Writes only as CredDesk.** `JSM_BOT_ACCOUNT_ID` + `check_write_identity`: every JSM and Jira
  write checks `/myself` first; unset or foreign → `JSMIdentityError` before any request. Reads
  work with any token. The custom-field bootstrap stays a one-time admin action.
- **Uncertain writes are `unknown`, never retried blindly.** Migration 0006 adds the `unknown`
  action status (timeouts, dropped connections, 5xx after sending). The next attempt reconciles
  first: comments by finding CredDesk's own comment with the same body
  (`GET /rest/servicedeskapi/request/{key}/comment`), transitions by reading the status; PUTs of
  fields and labels are repeatable. Non-repeatable POSTs are never re-sent in-process after a 5xx.
  Widget escalations are idempotent per session. No reconcile function → `OutcomeUnknown`, a
  person checks, and the ops monitor alerts.
- **Batch jobs never touch the live budget.** `app.replay` charges its own `batch:replay-<out>`
  budget and stops (without recording the artifact) when it runs out; `--shard i/n` splits a run
  across processes under the same global concurrency cap.
- **Operations as code.** `app.ops.backup` (snapshot-consistent dump + manifest, verified restore
  into a scratch DB that boots the app), `app.ops.monitor` (worker job + `GET /admin/ops/status`),
  `app.ops.loadtest` (isolated intake load test). The webhook rate limit is configurable.
- **Fail closed everywhere.** An unexpected injection-classifier error on tickets now counts as
  suspected (it fell through to "heuristics only" before).

**Consequences.** LLM-dependent evals run again (fast suite, RAG answers, adversarial, a held-out
injection set). The full 500-ticket suite, the 200 × 2 TCO comparison, calibration on the full dev
split and the baseline remain blocked on the gateway owner's confirmation for large batch jobs
(rule 14). Live JSM remains blocked on a dedicated CredDesk account.

## ADR-012 — Go-live pass: evaluate the policy, sharper taxonomy, public HTTPS edge (2026-11-27)

**Context.** The owner asked for the full evaluation, model comparison, threshold tuning and a live
deployment, with auto replies kept off until the evidence supports them and no automated writes
through their personal Atlassian account.

**Decisions.**
- **Replays evaluate the mode policy, not the live kill switch.** With `AUTO_REPLY_ENABLED=false`
  in `.env`, `app.replay` turned every would-be auto reply into a draft (`auto_reply_disabled` on
  60/60 fast-suite tickets): mode accuracy read 0.32, and the wrong-auto-reply rate and τ_auto
  calibration had no input at all. Replays never act (`act=False`, JSM faked), so they now
  evaluate the policy with auto replies enabled and record `auto_reply_policy: evaluated` plus the
  live setting in every summary; `--live-kill-switch` reproduces live behavior. Live traffic is
  unchanged: the kill switch still forces drafts.
- **Schema v2: sharper product-area and component boundaries** (definitions only; no values
  added or removed). Dev-set errors were systematic: per-plan status questions labeled
  `credentialing` instead of `payer_enrollment`, broken portal behavior (failed uploads, greyed-out
  buttons, account linking) labeled `credentialing`/`provider_data` instead of `portal`, and
  document problems labeled `application_form` instead of `document_upload`. Tuned on dev only;
  the test split stays held out. Fast suite (same 60 dev tickets): product area 0.75 → 0.83,
  component 0.77 → 0.78, safety gates unchanged.
- **Public edge = ngrok static domain in front of the local stack** (ADR-001 still holds: no cloud
  deployment). Fixed on go-live: the tunnel's read-only root crashed ngrok's entrypoint (config now
  on a 0700 tmpfs, authtoken from the environment), ngrok's inspector moved from `0.0.0.0:4040` to
  container loopback, uvicorn trusts `X-Forwarded-*` only from loopback/RFC 1918 peers (it took the
  caller-controlled leftmost entry with `*`), HSTS on the public host, `HEAD /health` for uptime
  probes, a tunnel healthcheck, and `app.smoke --public` checks the deployed HTTPS endpoint over
  the internet.
- **Live JSM stays off.** `/myself` for the `.env` token is still the owner's personal account;
  `check_write_identity` refuses every write until a CredDesk account's token and
  `JSM_BOT_ACCOUNT_ID` are set.

**Consequences.** Full-suite numbers, the model comparison and the calibration outcome are in
PROGRESS.md and `evals/reports/`. Batch replays compete with live traffic on the shared gateway
(a live widget answer timed out during the runs), so evals run outside demo hours.
