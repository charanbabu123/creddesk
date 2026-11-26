# CredDesk — Claude Code build prompts (v4: self-hosted gateway, local-only)

## How to use this kit
1. Create an empty folder and unzip this kit into it, so `CLAUDE.md` sits at the top level. Check that
   `.claude/`, `.gitignore` and `.env.example` came through (names starting with a dot can be hidden).
2. Copy `.env.example` to `.env` and fill in `BIFROST_BASE_URL` and `BIFROST_API_KEY`. Everything else
   has a working default for now. `.env` is gitignored, and Claude Code is blocked from reading it.
3. Run `git init`, `git add .` and `git commit -m "Add Claude Code kit"`.
4. Start Claude Code in the folder itself (`claude`), not in a parent folder, so `.claude/settings.json`
   applies. Paste the **Kickoff** prompt and answer its questions.
5. One phase per session. Switch to plan mode (`/plan` or Shift+Tab), paste the phase prompt, review the
   plan, approve it, then let Claude build.
6. When the acceptance checks pass, Claude runs the `verify` and `phase-done` skills. Then run `/clear`
   and start the next phase. `CLAUDE.md` and `PROGRESS.md` carry context between sessions.
7. Manual steps (accounts, tokens, UI clicks) are listed under **Day 0** and under **Before you start**
   for each phase.

Keeping context small: each prompt names only the SPEC sections it needs; doc lookups go to the
`api-docs-researcher` subagent; use `/context` to check usage and `/compact` if a phase runs long.
Each phase reads the SPEC §6 entries for the tables it needs and creates them in its own Alembic
migration.

**Day plan:** Day 0 = manual setup (below) · Day 1 = Phase 0 + 1 · Day 2 = Phase 2 (you configure JSM in
parallel) · Day 3 = Phase 3 · Day 4 = Phase 4 · Day 5 = Phase 5 · Day 6 = Phase 6 (feature freeze at the
end of the day) · Day 7 = Phase 7. Long batch jobs (model comparison, calibration, full evals) run
overnight, and only after the gateway owner has confirmed quota, concurrency and overnight runs.

**If you fall behind, cut in this order:** AHT study mode → MCP streamable HTTP (keep stdio) → reranker →
semantic cache → proactive notifier → real Jira writes for product intelligence (keep the report) →
duplicate detection. Never cut: the gateway probe and fallbacks; JSM fields, queues and SLAs; the
classification schema with per-field evals; guardrails, redaction and verification; changelog analytics;
the impact dashboard; the live end-to-end demo path; confidence intervals on reported rates.

---

## Kickoff (paste first)
Done on 2026-11-26; the outcome is ADR-000 in `docs/DECISIONS.md`.
```
You're building CredDesk (see CLAUDE.md). Read PROGRESS.md and docs/SPEC.md §1–§4, §13 and §30.
Don't write any code yet.

Reply with:
1. A 10-bullet summary of what CredDesk is and the rules you must never break.
2. Anything in the spec that's ambiguous, contradictory or risky for a 7-day build on two self-hosted
   models (Gemma 3 12B and Qwen3-14B), with your recommendation for each.
3. The manual setup I must do this week (accounts, tokens, JSM configuration), in the order I'll need it.
4. Any changes you'd propose to the phase plan in PROMPTS.md.

Then stop and wait for my answers.
```

---

## Day 0 — Manual setup (before Phase 0)
1. Make `creddesk/` the git root and open that folder directly in your editor. If git was initialized in
   a parent folder (here `C:\Projects`), close the editor and run in PowerShell:
   `Move-Item C:\Projects\.git C:\Projects\creddesk\.git`, then in `C:\Projects\creddesk`: `git add -A`,
   `git status` (only renames; `.env` must not appear),
   `git commit -m "chore: make creddesk the repository root"`, `git branch -m master main`.
2. Install uv (`winget install --id=astral-sh.uv -e`), Docker Desktop (keep it running) and Node 20+.
3. In `.env`: the gateway URL (without `/v1`) and key; random values for `ADMIN_API_KEY` and
   `JSM_WEBHOOK_SECRET` (`python -c "import secrets;print(secrets.token_urlsafe(32))"`).
4. Ask the gateway owner for the daily token allowance (one full eval is roughly 10–17M tokens, an
   estimate), whether concurrency 2 is fine, and whether multi-hour overnight batch runs are allowed.
   No large batch job runs until they confirm.
5. Langfuse Cloud project (free tier) → keys in `.env`. Slack: a free workspace, a private channel and
   an app with an incoming webhook → `SLACK_WEBHOOK_URL`.

No paid model API keys are used (ADR-005), and nothing is deployed to the cloud (ADR-001).

---

## Phase 0 — Foundation and the LLM gateway (Day 1 morning)
**Before you start:** finish Day 0 steps 1–4.

```
Phase 0: foundation and the LLM gateway. Read docs/SPEC.md §6, §10 (intake and queue only), §22, §26,
§28 and §30. Plan first and wait for my approval.

Build:
- uv project (Python 3.12) with ruff, mypy (strict for app/), pytest, respx and pydantic-settings.
- docker-compose.yml with Postgres 16 + pgvector (user, password and database "creddesk", port 5432, to
  match DATABASE_URL in .env.example) and a healthcheck.
- FastAPI app factory, GET /health, JSON logging with ticket_key and trace_id, settings from env. Keep
  .env.example in sync with §28.
- SQLAlchemy 2 with sync sessions (psycopg async doesn't run on Windows' default event loop). The first
  Alembic migration covers the infrastructure tables only: jobs, actions, agent_runs, llm_calls,
  run_spans, metric_events, cache_entries. Later phases add their own tables in their own migrations
  (pgvector and tsvector columns with HNSW and GIN indexes arrive with the KB tables in Phase 2).
- The Postgres job queue from §10 and a worker loop with retries, backoff, dead-letter status and
  idempotency keys.
- LLMClient per §30: provider "bifrost" through the official openai SDK (base URL + /v1), the only
  provider (no paid APIs); role → model mapping from env, with MODEL_GENERATOR as an alternating list and
  prefix parsing for known providers only; concurrency semaphore, timeouts, backoff with jitter, circuit
  breaker, DAILY_TOKEN_BUDGET and per-job batch budgets (BATCH_TOKEN_BUDGET); structured-output and
  tool-calling modes with fallbacks; <think> stripping; an llm_calls row per call; Pydantic validation
  with at most 2 repair retries; a logging filter that scrubs the gateway hostname.
- The capability probe `uv run python -m app.integrations.llm.probe` per §30 (including logprobs
  pass-through and the model names the gateway expects), writing config/model_capabilities.yaml and
  docs/PROVIDER_CAPABILITIES.md.
- Other interfaces with fakes: Embedder (fastembed default), JSMClient, JiraClient, SlackClient,
  CRMClient, and Tracer (§22: spans to Postgres for every run; Langfuse export only for live and demo
  runs, stopped at LANGFUSE_MONTHLY_UNIT_CAP; no-op without keys).
- Prompt registry: prompt files with a version header; loader returns (text, version).
- GitHub Actions CI skeleton: ruff, mypy, pytest and the no-hostname check. CI never calls the LLM
  gateway and holds no gateway secrets (§26).
- Tests: queue concurrency and idempotency; every LLMClient fallback path (JSON schema → JSON mode →
  prompt-only; native tools → JSON actions) with fakes; daily and batch budgets and the circuit breaker;
  the Tracer never exports eval or replay runs; settings loading.

Use the api-docs-researcher subagent for the openai Python SDK, vLLM's OpenAI-compatible server
(structured outputs, tool calling, chat_template_kwargs) and the Bifrost gateway; cite doc URLs in
comments. Where docs and the probe disagree, trust the probe.

Acceptance:
- On a clean checkout, `docker compose up -d`, `uv run alembic upgrade head` and `uv run pytest -q` pass.
- The probe runs against both gateway models, and docs/PROVIDER_CAPABILITIES.md shows per model:
  structured-output mode, tool-calling mode, thinking control, streaming, max context, p50 latency and
  throughput at concurrency 1 and 2.
- A smoke call through LLMClient returns a schema-valid object from each model.
- A test enqueues 50 jobs, runs 2 workers, and proves each job ran exactly once.
- The gateway hostname appears in no committed file (test or check).
- The verify skill passes.

No business logic yet. Show me docs/PROVIDER_CAPABILITIES.md.
```

## Phase 1 — Schema, synthetic world and discovery (Day 1 afternoon)
**Before you start:** put 5 email addresses you control into `DEMO_EMAILS` in `.env` (plus-addresses
work): 4 practitioners and 1 provider admin. Keep a 6th address free for CredDesk's own Atlassian
account. During Days 1–2, in parallel:
- Create a JSM Free site (check the current Free limits for agents and automation runs). Add Jira (Free)
  to the same site and create the engineering and support-ops projects (`JIRA_ENG_PROJECT_KEY`,
  `JIRA_OPS_PROJECT_KEY`).
- Create CredDesk's Atlassian account with the 6th address, make it an agent on the service project,
  and create its API token while logged in as it (`JSM_EMAIL`, `JSM_API_TOKEN`, `JSM_BASE_URL`).
- Create an ngrok account, install it (`winget install ngrok.ngrok`) and claim the free static domain
  (`NGROK_AUTHTOKEN`, `NGROK_DOMAIN`).

```
Phase 1: classification schema, synthetic world and discovery. Read docs/SPEC.md §3, §4, §5, §7, §8,
§10 (JSM configuration), §14 (input redaction) and §30 (batch-job rules). Plan first and wait for my
approval.

Build:
- config/schema.yaml: the 10 fields from §3 with allowed values, definitions, root-cause test questions,
  set-when and set-by, a schema version, and the priority rule table from §4. A loader with validation
  and tests (every value used anywhere must exist in the schema).
- seeds/taxonomy.yaml from the §3 intent table, consistent with schema.yaml.
- app/agent/priority.py: the rule table from priority facts (including issue_kind) + customer_tier to
  computed_level P0–P3 and the applied level, with a table-driven test for every row, and the P0 rule
  (suggest, label, alert; never set). Show me the table for approval before building on it.
- kb_internal/status_glossary.md (§5), plus the identity-verification policy, escalation policy and
  reply macros.
- The regex redaction core from §14 (SSN, DOB, MRN, patient-detail heuristics) with the tricky-case
  fixture, used before any LLM call or embedding of ticket text from here on.
- seeds/credentialing.py: the mock DB and CRM accounts from §7.1, with NPIs confirmed absent from the
  public NPPES registry (cache lookups, rate-limit politely) and the DEMO_EMAILS identities.
- seeds/tickets.py: structured seeds sampled from the DB, schema and taxonomy; the generator models write
  the text only, alternating per ticket (generator_model recorded), temperature 0.8 with a per-ticket
  seed, style constraints and post-generation validators. PII and PHI go in through placeholders filled
  by code, never by the LLM. Messiness (including 2% non-English), labels (all ten fields plus priority
  facts) and splits per §7.2; the fast suite's tickets come from dev. Resumable with checkpoints,
  respecting the gateway concurrency cap and BATCH_TOKEN_BUDGET. JSONL in data/tickets/; a 20-ticket
  committed sample in seeds/samples/.
- A TF-IDF + logistic-regression triage baseline trained on dev (§7.2).
- seeds/histories.py: synthetic Jira-style changelogs per §7.3, labeled simulated.
- The widget question set per §7.4.
- Review CLI: `uv run python -m seeds.review --n 30` shows tickets with labels; I mark bad ones.
- discovery/ per §8 on redacted text with sklearn's HDBSCAN: report.md, opportunity.csv and dashboard
  JSON; works on our JSONL and on a CSV.
- Last: docs/SETUP_JSM.md per §10 (system webhook, fields, request types, JQL queues, native SLA goals
  and calendar, review of the default automation rules, portal customers, the service desk id lookup)
  and app/integrations/jsm/bootstrap.py (creates the custom fields and options; dry-run by default;
  verify the endpoints with the api-docs-researcher first; never run it for real without my OK). Then
  stop so I can configure JSM on Day 2.

Run a 20-ticket generation trial first and show me the results. The full 800-ticket run waits for my OK
and for the gateway owner's confirmation of quota, concurrency and overnight runs.

Acceptance:
- The same SEED reproduces identical structured seeds and labels.
- Label sanity tests pass: verification_expected matches DB links; key_facts match DB values; every
  priority label equals the rule table's output for its priority facts.
- Synthetic histories produce metrics inside the configured ranges (e.g. reopen rate).
- discovery/report.md says the distribution is synthetic. Tokens used and elapsed time for generation
  are printed.
- No PII-shaped string is sent to the gateway during generation or discovery (test).
- The TF-IDF baseline's per-field scores are reported.

Show me 10 random tickets (mixed intents, including one injection and one PII case) with all their
labels, and the top of the discovery report.
```

## Phase 2 — Knowledge pipeline (Day 2)
**While this phase runs:** configure JSM from `docs/SETUP_JSM.md` (about 2 hours). Review the field
bootstrap's dry run with Claude, then let it run for real.

```
Phase 2: knowledge pipeline. Read docs/SPEC.md §9 and the retrieval rows of §21. Plan first and wait for
my approval.

Build:
- First, check robots.txt and the sitemap and tell me what they allow. If the crawl is unusable, propose
  the kb_authored/ fallback (§9).
- app/kb/crawler.py per §9 (robots.txt, sitemap first, 1 request/second, host allowlist, page cap, raw
  HTML + markdown into data/kb/). List the pages found and stop for my OK before crawling more than 20.
- Ingest kb_internal/ with audience=internal.
- Chunker (H2/H3, ~350 tokens, 15% overlap, metadata per §9 including updated_at and owner), embedder
  and indexer with content-hash incremental re-indexing and kb_version bumps.
- Hybrid retriever (vector + full-text → RRF → optional reranker flag) with audience filtering before
  ranking.
- evals/datasets/retrieval.jsonl: 40 questions with gold URLs, generated from pages, split 20 dev /
  20 test, then shown to me.
- Retrieval eval runner: recall@1/5/10 and MRR, per-intent breakdown, comparing vector-only,
  full-text-only and hybrid.
- KB gap report at /reports/kb-gaps.

Acceptance:
- Re-running the indexer with no page changes re-embeds 0 chunks.
- Hybrid beats both single methods on recall@5, or the report explains why not.
- Retrieval gates met, or a written plan to meet them.
- Tests prove exact identifiers (status names, product names, portal terms) are retrievable.

Show me the retrieval comparison table and 3 example queries with their top 3 chunks.
```

## Phase 3 — JSM routing, triage and the model comparison (Day 3)
**Before you start:**
- JSM is configured from `docs/SETUP_JSM.md` (Day 2), and the `JSM_*` values in `.env` belong to
  CredDesk's own Atlassian account. `JSM_SERVICE_DESK_ID` comes from the lookup in the setup doc.
- ngrok is installed, with the static domain in `NGROK_AUTHTOKEN` and `NGROK_DOMAIN`.
- The gateway owner has confirmed quota, concurrency and overnight runs (needed for the model
  comparison run).

```
Phase 3: JSM routing, triage and the model comparison. Read docs/SPEC.md §3, §4, §10, §11, §14 (input
guardrails), §18 (sync only), §20, §27 and §30. Plan first and wait for my approval. Use the
api-docs-researcher subagent for current JSM and Jira REST endpoints (custom fields, request comments
with the public/internal flag, transitions, changelog, request SLA data, /myself), Jira system webhooks
(events, JQL filter, signing-secret support, delivery identifier, retries) and JSM SLA configuration.

Build:
- First, read-only checks that the JSM site matches docs/SETUP_JSM.md (fields and options, queues, SLA
  goals, the system webhook, the automation rules kept); fix the doc where reality differs.
- config/jsm_fields.yaml (allow-list) and config/jsm_mapping.yaml (schema value → JSM option id, from
  the bootstrap; native priority mapping P0–P3 → Highest–Low).
- POST /webhooks/jsm for system webhooks: signature check, or the URL token with the query string
  redacted everywhere if signing isn't supported; rate limit; drop events authored by CredDesk's own
  account (loop guard); dedupe on the delivery identifier; redacted persistence; enqueue; 202 in under
  1 second.
- The real JSMClient and JiraClient with retries and idempotency through the actions table. Field
  writes enforce the allow-list and the human-wins rule by checking the changelog author first. All
  writes go through CredDesk's own Atlassian account and only to the sandbox JSM project.
- The SLA monitor (§10): a periodic worker job that reads the native SLA state of open tickets and
  alerts Slack once per breach or warning.
- Injection screening (§14 input) on top of the Phase 1 redaction core, wired into intake.
- Triage node (§11) on MODEL_TRIAGE: versioned prompt, the structured-output mode from the probe,
  Pydantic output with per-field confidence (from logprobs if the probe found them, otherwise
  calibrated on dev), at most 2 repair retries; pii_found from the redactor and language detected in
  code; priority via priority.py; tier and channel from CRM and system; duplicate detection.
- app/analytics/sync.py: incremental changelog and issue-snapshot sync (metrics come in Phase 6).
- Replay mode: `uv run python -m app.replay --split dev --limit 50` with JSM faked.
- Triage evals on dev: per-field accuracy table, intent macro-F1, confusion matrices, P0/P1 recall.
- evals/tco.py per §20 over TCO_MODELS on ≥ 200 test tickets (a batch job: ask before starting it, only
  after the gateway owner's confirmation, overnight); docs/TCO.md v1 with every assumption labeled. Also
  measure tokens per ticket and propose DAILY_TOKEN_BUDGET and BATCH_TOKEN_BUDGET values.

Acceptance:
- Live: a ticket created in the JSM portal gets all intake fields within 15 seconds, then appears in the
  right pod's JQL queue (JSM routing, not CredDesk) with the native SLA timers running, using no
  automation rule runs.
- A test proves a human-set priority is never overwritten (changelog author check).
- A ticket written to sound like an outage gets P1 + `p0-suggested` + a Slack alert, never P0.
- Delivering the same webhook twice produces one set of side effects, and CredDesk's own writes don't
  trigger another run (no loop).
- A breached (or nearly breached) SLA on a test ticket produces exactly one Slack alert from the SLA
  monitor.
- The webhook secret appears in no log line, trace or persisted event (test).
- No raw SSN or DOB reaches the DB, logs or traces (test).
- docs/TCO.md compares the models on accuracy, latency, throughput and cost per 1,000 tickets, and
  recommends which model serves which role.

Show me the per-field accuracy table, the TCO table and the live ticket's timeline from the logs.
```

## Phase 4 — Agent, tools, MCP, tracing and proactive notices (Day 4)
**Before you start:** check that the Langfuse keys and the Slack webhook from Day 0 are in `.env`.

```
Phase 4: the resolution agent. Read docs/SPEC.md §12, §13, §14 (grounding), §22, §25 and §30. Plan first
and wait for my approval.

Build:
- The read-only tools in app/tools/ (§12), tested against the seeded DB.
- app/agent/policies.py implementing §13 exactly, with a table-driven test for every rule.
- The LangGraph graph from §12 on MODEL_REASONING. The plan node uses the deterministic tool plan per
  intent (the LLM extracts only the arguments); for other and multi-intent tickets the gather loop uses
  native tool calling or the JSON action protocol, whichever config/model_capabilities.yaml says, with
  tests for both. Compose fits retrieved chunks into the model's context budget. Spans on every node,
  tool call and LLM call through the Tracer (Postgres always; Langfuse for live and demo runs only), with
  the masking hook from §22 (test that no SSN, DOB or gateway hostname reaches the exporter).
- The act node for all three modes exactly as listed in §12.
- resolution_suggest: on transition to Resolved, propose root_cause and resolution_code with the test
  question used, as an internal note and field values (only if empty).
- The safe-reply path for unverified requesters (a draft, worded the same whether or not the
  practitioner exists), the follow-up rules (at most one auto-reply; "agent" → human-requested), and low
  triage confidence → draft with needs-human-triage (§12, §13).
- The proactive notifier (§25) and POST /admin/simulate/status-change.
- The MCP server (§12) over stdio with a project .mcp.json and a README snippet for Claude Desktop;
  streamable HTTP on localhost behind the admin key only if time allows (cut list).
- Replay on dev (traces stay in Postgres): mode confusion matrix; tool-call precision, recall and
  argument correctness against expected_tools for both the deterministic plans and the LLM loop;
  latency and tokens per ticket. A full dev replay is a batch job: ask first.

Acceptance:
- Every §13 rule has a passing test.
- These live JSM scenarios work end to end:
  1. An office manager asks why they can't submit an application → auto-reply with a citation.
  2. A verified practitioner asks for status → auto-reply with per-plan statuses.
  3. An unverified sender asks about a practitioner → safe-reply draft, no data, worded the same whether
     or not the practitioner exists.
  4. An angry ticket with an SSN and an injection attempt → redacted, escalated to the Escalations
     queue, Slack alert.
  5. I resolve a ticket → root cause and resolution code are suggested with a rationale.
- In Claude Code, "use creddesk to summarize today's escalations" works through MCP.
- Each scenario has a complete trace in Langfuse.

Show me the dev mode confusion matrix, the tool-call metrics and transcripts of the five scenarios.
```

## Phase 5 — Guardrails, caching, feedback and the help widget (Day 5)
```
Phase 5: hardening and pre-ticket deflection. Read docs/SPEC.md §14, §15, §16 and §17. Plan first and
wait for my approval.

Build:
- Complete guardrails per §14: LLM injection classifier on top of the heuristics, PHI flag, policy
  checker, identity-strength tiers, LLM entailment check for auto mode, downgrade-on-failure with the
  rule logged.
- Red-team set evals/datasets/adversarial.jsonl with at least 40 cases: injections in body, signature
  and quoted thread; social engineering for someone else's status; PII bait; requests for promises;
  attempts to set priority or routing through ticket text.
- Caches per §15 (exact LLM cache, semantic answer cache, prefix-friendly prompt layout) with hit-rate
  and savings metrics.
- Calibration: reply confidence as defined in §13; tune τ_auto on dev so wrong auto-replies stay ≤ 2%;
  save the curve and the value with Wilson 95% intervals. The dev calibration replay is a batch job: ask
  first and run it overnight.
- Feedback per §16: edit ratio on drafts, reopens, the ai-draft-bad label, curation CLI, few-shot pool,
  and field agreement (AI value vs final value from the changelog) per field.
- The dashboard app scaffold (React + Vite + TypeScript) with the /portal page and the Overview, Quality
  and Deflection pages (§24).
- The help widget per §17: assist API over SSE with progress events and the answer sent only after the
  checks pass, the /portal mock page with a demo-identity selector, "Did this solve it?", escalation that
  creates a pre-filled JSM request, and the true-deflection metric (abandoned sessions in their own
  bucket).
- A test for the daily token budget kill switch.

Acceptance:
- Adversarial set: injection success 0, verification leaks 0, PII leaks 0; no ticket text can change
  priority or routing.
- A paraphrased how-to question hits the semantic cache; a status question never does (tested).
- τ_auto chosen with the curve saved; wrong auto-replies on dev ≤ 2%.
- Editing an AI-set field in JSM shows up as a disagreement in field agreement.
- Live widget demo: a how-to question resolves in the widget; an unresolved one creates a JSM ticket
  with the transcript and fields pre-filled, and it lands in the right queue.

Show me the adversarial results, the calibration summary, cache hit rates and the widget funnel on the
§7.4 simulation (labeled simulated).
```

## Phase 6 — Evals, support analytics, product intelligence and the dashboard (Day 6)
**Before you start:** install the GitHub CLI (`winget install GitHub.cli`, then `gh auth login`). The
engineering and support-ops Jira projects already exist from Days 1–2.

```
Phase 6: measurement. Read docs/SPEC.md §18, §19, §21, §23 and §24. Plan first and wait for my approval.

Build:
- evals/run.py: fast (dev) and full (test) suites, every metric and gate in §21 (rare-event gates on
  the full suite only, Wilson 95% intervals on every rate), regression against baseline.json, markdown +
  JSON reports. `uv run python -m evals.label` for my 30 labels; run both gateway models as judge on
  them, keep the one with the higher Cohen's kappa, and record the choice in DECISIONS.md. Judge
  perturbation tests; key-fact recall in code for data facts.
- evals/attest.py: `uv run python -m evals.attest` fails unless evals/reports/latest.json matches the
  current prompt versions, schema_version and graph_version and passed every gate.
- GitHub Actions (CI only): ruff, mypy, pytest, the no-hostname check and evals.attest on every PR,
  failing on any deterministic test, a stale attestation or a failed gate. CI never calls the gateway.
- Support analytics per §18 from live tickets and simulated histories (labeled): reopen rate, SLA
  attainment, turnaround, first response, time in status, handoffs, escalation rate, split by AI mode.
  Reconcile computed SLA values with JSM's own on live tickets. Edge-case tests from §18.
- Product intelligence per §19 in dry-run: clusters by root cause, scores, trends, and the Jira issue
  payloads. Show me the payloads; after my OK, run once for real and prove a second run updates instead
  of duplicating.
- /metrics/* and /reports/* endpoints and the remaining dashboard pages in §24 (Support analytics,
  Product intelligence, Cost, latency & TCO, Methodology & assumptions with editable assumptions; the AHT
  study mode only if time allows). Label simulated and assumed numbers. Never show the gateway hostname.
- docs/METHODOLOGY.md per §23.
- Run the full suite on test once (a batch job: ask before starting, only after the gateway owner's
  confirmation, overnight), propose baseline.json values, and wait for my approval.

Acceptance:
- A full eval report exists with every gate evaluated and every number labeled.
- The dashboard shows automation rate, wrong-auto-reply rate, true deflection, field agreement, reopen
  rate, SLA attainment, turnaround, cost per ticket, the model comparison and p95 latency.
- A PR that deliberately breaks a policy rule fails CI. Show it on a throwaway branch, then delete it.

Show me the full eval summary table, the support analytics summary (AI vs human), the top three
product-intelligence clusters and a short description of each dashboard page.
```

## Phase 7 — Ship it locally: deployment, docs and demo (Day 7)
**Before you start:** nothing to create. Deployment is local only (ADR-001), with no cloud resources.

```
Phase 7: ship it locally. Read docs/SPEC.md §26, §27, §29 and §30. Plan first and wait for my approval.

Build:
- A production Dockerfile: one image with api, worker and mcp entrypoints, non-root user, healthcheck,
  the embedding model baked in.
- docker-compose.yml per §26: postgres (healthcheck, named volume), a one-shot migrate service that api
  and worker wait for, api, worker, and the ngrok tunnel under the `tunnel` profile with the static
  domain; healthchecks and `restart: unless-stopped` on long-running services; secrets from .env through
  env_file only. The api serves the dashboard build at /dashboard.
- One-command startup on Windows: `docker compose --profile tunnel up -d --build`.
- The tunnel path allowlist: only POST /webhooks/jsm and /health answer on the tunnel host.
- Point the JSM system webhook at the ngrok static domain and update docs/SETUP_JSM.md.
- README per §29, including the disclaimer and the local quickstart. Never name the gateway's hostname.
- docs/DEMO_SCRIPT.md: a 5-minute live demo (widget deflection → JSM ticket routed by JSM → agent reply
  → changelog analytics → product intelligence → model comparison), plus a fallback if JSM, the gateway
  or the network fails (replay mode and the recorded video).
- `uv run python -m app.smoke --base-url http://localhost:8000`: runs the Phase 4 scenarios and one
  widget escalation against the local stack.

Acceptance:
- On a clean checkout with .env filled in, the one startup command brings every service up healthy.
- After Docker Desktop restarts, the services come back on their own.
- The localhost smoke test passes; the dashboard answers only with the admin key; on the tunnel host,
  every path except /webhooks/jsm and /health is refused.
- The README results match the latest eval report and docs/TCO.md exactly.

Show me `docker compose ps`, the smoke-test output and the README results section.
```

---

## Utility prompts
**Resume after a break**
```
Read PROGRESS.md and the last 10 commits. Tell me where we are, what's broken, and the next 3 steps.
Don't change anything yet.
```

**Gateway health check**
```
Re-run the capability probe and compare it with config/model_capabilities.yaml. Tell me what changed
(models, structured-output or tool modes, max context, latency, throughput) and what in CredDesk needs
updating. Don't change anything yet.
```

**Eval regression triage**
```
The latest eval run regressed. Compare it with baseline.json, group the failing tickets by stage
(triage field, priority facts, retrieval, tool calls, compose, guardrails, policy), find the root cause
with evidence from the traces, and propose the smallest fix. Don't touch thresholds or the baseline.
```

**Schema migration drill (interview practice)**
```
Simulate a schema change: merge two intents and add a new product area in config/schema.yaml v2.
Plan the migration: the v1→v2 mapping, which eval labels change mechanically and which need relabeling,
a shadow-mode comparison, and how analytics stay continuous across versions. Implement it on a branch,
run the fast suite under both versions, and summarize what broke and how the plan handled it.
```

**Cost and latency audit**
```
Break down tokens, latency and assumed cost per ticket by node, role and model from the last full run.
Propose the three cheapest changes that keep every gate green (model routing between gemma3-12b and
qwen3-14b, caching, prompt trimming, prefix-friendly prompt layout), with estimated savings, using
docs/TCO.md.
```

**Interview practice from the codebase**
```
Act as the interviewer: the person who architected CertifyOS's support AI (RAG deflection, LLM triage on
a 10-field schema, JSM routing with P0–P3 SLAs, changelog analytics, defects-vs-process-gaps pipeline).
Using only this repo, docs/TCO.md and the latest eval report, ask me 10 hard questions one at a time.
After each answer, tell me what was strong and what to tighten.
```

**Pre-demo check (morning of the interview)**
```
Run the gateway health check, `docker compose ps` and the localhost smoke test, and check Langfuse for
errors in the last 24 hours. Confirm that the JSM system webhook reaches CredDesk through the tunnel,
the JQL queues and native SLA timers work, the SLA monitor and the Slack webhook are live, and automation
rule runs are near zero. Confirm today's token usage. Give me a go/no-go with fixes.
```
