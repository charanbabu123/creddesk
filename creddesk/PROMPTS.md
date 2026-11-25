# CredDesk — Claude Code build prompts (v3: self-hosted gateway)

## How to use this kit
1. Create an empty folder and unzip this kit into it, so `CLAUDE.md` sits at the top level. Check that
   `.claude/`, `.gitignore` and `.env.example` came through (names starting with a dot can be hidden).
2. Copy `.env.example` to `.env` and fill in `BIFROST_BASE_URL` and `BIFROST_API_KEY`. Everything else
   has a working default for now. `.env` is gitignored, and Claude Code is blocked from reading it.
3. Run `git init`, `git add .` and `git commit -m "Add Claude Code kit"`.
4. Start Claude Code in the folder (`claude`) and paste the **Kickoff** prompt. Answer its questions.
5. One phase per session. Switch to plan mode (`/plan` or Shift+Tab), paste the phase prompt, review the
   plan, approve it, then let Claude build.
6. When the acceptance checks pass, Claude runs the `verify` and `phase-done` skills. Then run `/clear`
   and start the next phase. `CLAUDE.md` and `PROGRESS.md` carry context between sessions.
7. Manual steps (accounts, tokens, UI clicks) are listed under **Before you start** for each phase.

Keeping context small: each prompt names only the SPEC sections it needs; doc lookups go to the
`api-docs-researcher` subagent; use `/context` to check usage and `/compact` if a phase runs long.

**Day plan:** Day 1 = Phase 0 + 1 · Day 2 = Phase 2 · Day 3 = Phase 3 · Day 4 = Phase 4 ·
Day 5 = Phase 5 · Day 6 = Phase 6 · Day 7 = Phase 7.

**If you fall behind, cut in this order:** reranker → semantic cache → proactive notifier → real Jira
writes for product intelligence (keep the report). Never cut: the gateway probe and fallbacks; JSM
fields, queues and SLAs; the classification schema with per-field evals; guardrails; changelog analytics;
the impact dashboard.

---

## Kickoff (paste first)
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

## Phase 0 — Foundation and the LLM gateway (Day 1 morning)
**Before you start:** install uv, Docker Desktop (keep it running) and Node 20+. Make sure `.env` has
your gateway URL and key. No Anthropic key is needed.

```
Phase 0: foundation and the LLM gateway. Read docs/SPEC.md §6, §10 (intake and queue only), §26, §28
and §30. Plan first and wait for my approval.

Build:
- uv project (Python 3.12) with ruff, mypy (strict for app/), pytest, respx and pydantic-settings.
- docker-compose.yml with Postgres 16 + pgvector (user, password and database "creddesk", port 5432, to
  match DATABASE_URL in .env.example) and a healthcheck.
- FastAPI app factory, GET /health, JSON logging with ticket_key and trace_id, settings from env. Keep
  .env.example in sync with §28.
- SQLAlchemy models and the first Alembic migration for every table in §6 (pgvector and tsvector
  columns, HNSW index on embeddings, GIN index on tsv).
- The Postgres job queue from §10 and a worker loop with retries, backoff, dead-letter status and
  idempotency keys.
- LLMClient per §30: provider "bifrost" through the official openai SDK (base URL + /v1) and an optional
  "anthropic" provider; role → model mapping from env; concurrency semaphore, timeouts, backoff with
  jitter, circuit breaker and DAILY_TOKEN_BUDGET; structured-output and tool-calling modes with
  fallbacks; <think> stripping; an llm_calls row per call; Pydantic validation with at most 2 repair
  retries.
- The capability probe `uv run python -m app.integrations.llm.probe` per §30, writing
  config/model_capabilities.yaml and docs/PROVIDER_CAPABILITIES.md.
- Other interfaces with fakes: Embedder (fastembed default), JSMClient, JiraClient, SlackClient,
  CRMClient.
- Prompt registry: prompt files with a version header; loader returns (text, version).
- GitHub Actions CI skeleton: ruff, mypy, pytest (no LLM calls yet).
- Tests: queue concurrency and idempotency; every LLMClient fallback path (JSON schema → JSON mode →
  prompt-only; native tools → JSON actions) with fakes; budget and circuit breaker; settings loading.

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
work).

```
Phase 1: classification schema, synthetic world and discovery. Read docs/SPEC.md §3, §4, §5, §7, §8 and
§30 (batch-job rules). Plan first and wait for my approval.

Build:
- config/schema.yaml: the 10 fields from §3 with allowed values, definitions, root-cause test questions,
  set-when and set-by, a schema version, and the priority rule table from §4. A loader with validation
  and tests (every value used anywhere must exist in the schema).
- seeds/taxonomy.yaml from the §3 intent table, consistent with schema.yaml.
- app/agent/priority.py: the rule table from priority facts + customer_tier to P0–P3, with a
  table-driven test for every row, and the P0 rule (suggest, label, alert; never set).
- kb_internal/status_glossary.md (§5), plus the identity-verification policy, escalation policy and
  reply macros.
- seeds/credentialing.py: the mock DB and CRM accounts from §7.1, with NPIs confirmed absent from the
  public NPPES registry (cache lookups, rate-limit politely) and the DEMO_EMAILS identities.
- seeds/tickets.py: structured seeds sampled from the DB, schema and taxonomy; MODEL_GENERATOR writes the
  text only. Messiness, labels (all ten fields plus priority facts) and splits per §7.2. Resumable with
  checkpoints, respecting the gateway concurrency cap. JSONL in data/tickets/; a 20-ticket committed
  sample in seeds/samples/.
- seeds/histories.py: synthetic Jira-style changelogs per §7.3, labeled simulated.
- The widget question set per §7.4.
- Review CLI: `uv run python -m seeds.review --n 30` shows tickets with labels; I mark bad ones.
- discovery/ per §8: report.md, opportunity.csv and dashboard JSON; works on our JSONL and on a CSV.

Run a 20-ticket generation trial first and show me the results before the full 800-ticket run.

Acceptance:
- The same SEED reproduces identical structured seeds and labels.
- Label sanity tests pass: verification_expected matches DB links; key_facts match DB values; every
  priority label equals the rule table's output for its priority facts.
- Synthetic histories produce metrics inside the configured ranges (e.g. reopen rate).
- discovery/report.md says the distribution is synthetic. Tokens used and elapsed time for generation
  are printed.

Show me 10 random tickets (mixed intents, including one injection and one PII case) with all their
labels, and the top of the discovery report.
```

## Phase 2 — Knowledge pipeline (Day 2)
```
Phase 2: knowledge pipeline. Read docs/SPEC.md §9 and the retrieval rows of §21. Plan first and wait for
my approval.

Build:
- app/kb/crawler.py per §9 (robots.txt, sitemap first, 1 request/second, host allowlist, page cap, raw
  HTML + markdown into data/kb/). List the pages found and stop for my OK before crawling more than 20.
- Ingest kb_internal/ with audience=internal.
- Chunker (H2/H3, ~350 tokens, 15% overlap, metadata per §9 including updated_at and owner), embedder
  and indexer with content-hash incremental re-indexing and kb_version bumps.
- Hybrid retriever (vector + full-text → RRF → optional reranker flag) with audience filtering before
  ranking.
- evals/datasets/retrieval.jsonl: 40 questions with gold URLs, generated from pages, then shown to me.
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
- Create a free Jira Service Management Cloud site and an agent API token; add the `JSM_*` values to
  `.env`.
- Install cloudflared or ngrok.
- Optional: add an `ANTHROPIC_API_KEY` if you want Claude Haiku in the model comparison.
- After Claude writes `docs/SETUP_JSM.md`, follow it to create the fields, queues, SLA goals and
  automation rules.

```
Phase 3: JSM routing, triage and the model comparison. Read docs/SPEC.md §3, §4, §10, §11, §14 (input
guardrails), §18 (sync only), §20, §27 and §30. Plan first and wait for my approval. Use the
api-docs-researcher subagent for current JSM and Jira REST endpoints (custom fields, request comments
with the public/internal flag, transitions, changelog), Jira Automation (web requests, "SLA threshold
breached" trigger) and JSM SLA configuration.

Build:
- docs/SETUP_JSM.md first, then stop so I can do it: request types; custom fields for the schema
  (select lists with the exact values from config/schema.yaml), AI confidence, AI mode and customer
  tier; queues per pod (Provider Support, Client Operations, Integrations & Engineering, Escalations);
  SLA goals per priority from §4 with the "Waiting for customer" pause; routing automation by fields;
  "SLA threshold breached" → Slack; webhook rules for created, comment added, transitioned and field
  changed; one portal customer per DEMO_EMAILS address; the tunnel URL.
- config/jsm_fields.yaml (allow-list) and config/jsm_mapping.yaml (schema value → JSM option id).
- POST /webhooks/jsm: secret check, rate limit, redacted persistence, enqueue, 202 in under 1 second.
- The real JSMClient and JiraClient with retries and idempotency through the actions table. Field
  writes enforce the allow-list and the human-wins rule by checking the changelog author first.
- First version of redaction and injection screening (§14 input) with a tricky-case fixture.
- Triage node (§11) on MODEL_TRIAGE: versioned prompt, the structured-output mode from the probe,
  Pydantic output with per-field confidence, at most 2 repair retries; priority via priority.py; tier
  and channel from CRM and system; duplicate detection.
- app/analytics/sync.py: incremental changelog and issue-snapshot sync (metrics come in Phase 6).
- Replay mode: `uv run python -m app.replay --split dev --limit 50` with JSM faked.
- Triage evals on dev: per-field accuracy table, intent macro-F1, confusion matrices, P0/P1 recall.
- evals/tco.py per §20 over TCO_MODELS on ≥ 200 test tickets (ask before starting the run);
  docs/TCO.md v1 with every assumption labeled.

Acceptance:
- Live: a ticket created in the JSM portal gets all intake fields within 15 seconds, and JSM automation
  (not CredDesk) moves it into the right pod queue with the right SLA timers running.
- A test proves a human-set priority is never overwritten (changelog author check).
- A ticket written to sound like an outage gets P1 + `p0-suggested` + a Slack alert, never P0.
- Delivering the same webhook twice produces one set of side effects.
- No raw SSN or DOB reaches the DB, logs or traces (test).
- docs/TCO.md compares the models on accuracy, latency, throughput and cost per 1,000 tickets, and
  recommends which model serves which role.

Show me the per-field accuracy table, the TCO table and the live ticket's timeline from the logs.
```

## Phase 4 — Agent, tools, MCP, tracing and proactive notices (Day 4)
**Before you start:** create a Langfuse project (the cloud free tier is fine) and add its keys to `.env`.
Create a Slack incoming webhook to a private channel.

```
Phase 4: the resolution agent. Read docs/SPEC.md §12, §13, §14 (grounding), §22, §25 and §30. Plan first
and wait for my approval.

Build:
- The read-only tools in app/tools/ (§12), tested against the seeded DB.
- app/agent/policies.py implementing §13 exactly, with a table-driven test for every rule.
- The LangGraph graph from §12 on MODEL_REASONING. The gather loop uses native tool calling or the JSON
  action protocol, whichever config/model_capabilities.yaml says, with tests for both. Compose fits
  retrieved chunks into the model's context budget. Langfuse spans on every node, tool call and LLM
  call, with the masking hook from §22 (test that no SSN, DOB or gateway hostname reaches the exporter).
- The act node for all three modes exactly as listed in §12.
- resolution_suggest: on transition to Resolved, propose root_cause and resolution_code with the test
  question used, as an internal note and field values (only if empty).
- The safe-reply path for unverified requesters.
- The proactive notifier (§25) and POST /admin/simulate/status-change.
- The MCP server (§12) with stdio and streamable HTTP, a project .mcp.json, and a README snippet for
  Claude Desktop.
- Replay on dev: mode confusion matrix; tool-call precision, recall and argument correctness against
  expected_tools; latency and tokens per ticket.

Acceptance:
- Every §13 rule has a passing test.
- These live JSM scenarios work end to end:
  1. An office manager asks why they can't submit an application → auto-reply with a citation.
  2. A verified practitioner asks for status → auto-reply with per-plan statuses.
  3. An unverified sender asks about a practitioner → safe reply, no data.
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
- Calibration: tune τ_auto on dev so wrong auto-replies stay ≤ 2%; save the curve and the value.
- Feedback per §16: edit ratio on drafts, reopens, the ai-draft-bad label, curation CLI, few-shot pool,
  and field agreement (AI value vs final value from the changelog) per field.
- The help widget per §17: assist API with SSE streaming, the /portal mock page with a demo-identity
  selector, "Did this solve it?", escalation that creates a pre-filled JSM request, and the
  true-deflection metric (abandoned sessions in their own bucket).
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
**Before you start:** create a Jira Software project for engineering issues and one for support-ops
improvements in the same Atlassian site; add their keys to `.env`.

```
Phase 6: measurement. Read docs/SPEC.md §18, §19, §21, §23 and §24. Plan first and wait for my approval.

Build:
- evals/run.py: fast and full suites, every metric and gate in §21, regression against baseline.json,
  markdown + JSON reports. `uv run python -m evals.label` for my 30 labels; run both gateway models as
  judge on them, keep the one with the higher Cohen's kappa, and record the choice in DECISIONS.md.
- GitHub Actions: fast suite on PRs that touch agent code, prompts or the schema (gateway URL and key as
  GitHub secrets, concurrency 1, exact cache), failing on any gate or regression.
- Support analytics per §18 from live tickets and simulated histories (labeled): reopen rate, SLA
  attainment, turnaround, first response, time in status, handoffs, escalation rate, split by AI mode.
  Reconcile computed SLA values with JSM's own on live tickets. Edge-case tests from §18.
- Product intelligence per §19 in dry-run: clusters by root cause, scores, trends, and the Jira issue
  payloads. Show me the payloads; after my OK, run once for real and prove a second run updates instead
  of duplicating.
- /metrics/* and /reports/* endpoints and every dashboard page in §24, with editable assumptions and the
  AHT study mode. Label simulated and assumed numbers. Never show the gateway hostname.
- docs/METHODOLOGY.md per §23.
- Run the full suite on test once (ask before starting), propose baseline.json values, and wait for my
  approval.

Acceptance:
- A full eval report exists with every gate evaluated and every number labeled.
- The dashboard shows automation rate, wrong-auto-reply rate, true deflection, field agreement, reopen
  rate, SLA attainment, turnaround, cost per ticket, the model comparison and p95 latency.
- A PR that deliberately breaks a policy rule fails CI. Show it on a throwaway branch, then delete it.

Show me the full eval summary table, the support analytics summary (AI vs human), the top three
product-intelligence clusters and a short description of each dashboard page.
```

## Phase 7 — Deploy, docs and demo (Day 7)
**Before you start:** create a GCP project with billing enabled and a budget alert.

```
Phase 7: ship it. Read docs/SPEC.md §26, §27, §29 and §30. Plan first, including a cost estimate for
each hosting option, and wait for my approval. Ask before creating any cloud resource.

Build:
- First, check that the LLM gateway accepts requests from Cloud Run (and from GitHub runners). If it
  doesn't, stop and propose the local-deployment-plus-tunnel fallback from §26.
- A production Dockerfile: one image with api, worker and mcp entrypoints, non-root user, healthcheck.
- Cloud Run deployment for the api (and the worker per the chosen option), Secret Manager wiring
  (including the gateway URL and key), managed Postgres with pgvector, migrations on deploy.
- GitHub Actions CD on main using Workload Identity Federation.
- Point the JSM automation rules at the Cloud Run URL and update docs/SETUP_JSM.md.
- README per §29, including the disclaimer. Never name the gateway's hostname.
- docs/DEMO_SCRIPT.md: a 5-minute live demo (widget deflection → JSM ticket routed by JSM → agent reply
  → changelog analytics → product intelligence → model comparison), plus a fallback if JSM, the gateway
  or the network fails (replay mode and the recorded video).
- A smoke-test script that runs the Phase 4 scenarios and one widget escalation against production.

Acceptance:
- The production smoke test passes; the dashboard is reachable behind the admin key; spend is within
  budget.
- The README results match the latest eval report and docs/TCO.md exactly.

Show me the deployed URLs, the smoke-test output and the README results section.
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
Run the gateway health check and the production smoke test, check Langfuse for errors in the last 24
hours, confirm the JSM rules, queues, SLA timers and the Slack webhook are live, and confirm today's
token usage. Give me a go/no-go with fixes.
```
