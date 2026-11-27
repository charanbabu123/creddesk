# CredDesk

AI support automation for a provider-credentialing platform: ticket triage, grounded answers from a
knowledge base and a (mock) credentialing database, a pre-ticket help widget, proactive notices, and
honest measurement of what the automation is worth.

> **Disclaimer.** Independent portfolio project, not affiliated with CertifyOS. It uses public
> information and synthetic data only. No real practitioners, patients or customer records.

## The problem

Credentialing support teams answer the same few questions all day ("where is my application?",
"what is missing?", "why can't I submit?"), while a small share of tickets is urgent, sensitive or
angry and needs a person quickly. CredDesk takes the first pass on every ticket:

- classifies it with a 10-field schema and computes priority from **rules**, never from the model;
- answers what can be answered safely (with citations), drafts what a person should check, and
  escalates what must go to a person — one mode per ticket, decided in code;
- deflects questions before a ticket exists (help widget) and prevents tickets with proactive
  "missing information" notices;
- measures everything, with every simulated or assumed number labeled.

## Architecture

```mermaid
flowchart LR
    subgraph JSM["Jira Service Management (owns routing, queues, SLAs)"]
        Portal[Customer portal / email] --> Issue[Ticket]
        Issue -->|system webhook, signed| Tunnel
        Queues[JQL queues + native SLA timers]
    end
    Tunnel[ngrok static domain<br/>only /webhooks/jsm + /health] --> API
    subgraph CredDesk["CredDesk (local Docker Compose)"]
        API[FastAPI<br/>webhooks · assist · admin · metrics] --> Jobs[(Postgres job queue)]
        Jobs --> Worker
        Worker --> Graph[LangGraph agent<br/>preprocess → triage → policy → verify → plan → gather → compose → check → decide → act]
        Graph --> Tools[Read-only tools<br/>verify · status · missing items · search_kb · CRM]
        Tools --> DB[(Postgres 16 + pgvector<br/>app data · KB chunks · FTS · traces)]
        Graph --> LLM[LLMClient<br/>budgets · breaker · PII tripwire]
        Graph -->|allow-listed writes, human-wins| Issue
        Widget[Help widget /portal] --> API
        Dash[React dashboard /dashboard] --> API
        MCP[MCP server, read-only] --> Tools
    end
    LLM --> GW[Self-hosted OpenAI-compatible gateway (vLLM)<br/>Gemma 3 12B · Qwen3 14B · Qwen3-Embedding 0.6B]
    Graph -->|alerts| Slack[Slack]
```

**Start here:** [docs/PROJECT_WALKTHROUGH.md](docs/PROJECT_WALKTHROUGH.md) explains the whole
system, the ticket lifecycle, data, setup, tests, demo and limitations.

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), decisions in
[docs/DECISIONS.md](docs/DECISIONS.md), the full spec in [docs/SPEC.md](docs/SPEC.md).

### Who does what: JSM vs CredDesk

| Concern | Owner |
|---|---|
| Routing, queues, assignment | **JSM** (JQL queues; CredDesk only sets the fields they read) |
| SLA timers and goals | **JSM** native SLAs; CredDesk's SLA monitor only *reads* them and alerts Slack |
| Classification, priority facts, priority level | **CredDesk** (LLM extracts facts; `app/agent/priority.py` applies the rule table) |
| P0 | **A human.** CredDesk sets P1 + label `p0-suggested` and alerts |
| Replies | **CredDesk** auto-replies only when policy allows; otherwise internal drafts for agents |
| Field values a human changed | **The human.** CredDesk checks the changelog author and never overwrites |
| Provider records | **Nobody from CredDesk.** All LLM tools are read-only |

CredDesk writes through its own Atlassian account, only to the sandbox project, only fields listed
in `config/jsm_fields.yaml` with allowed values, and every side effect is idempotent.

### Classification schema

| # | Field | Set by |
|---|---|---|
| 1 | request_type | portal choice; AI pre-fills for email |
| 2 | product_area | AI, agent confirms |
| 3 | intent (14 intents) | AI, agent confirms |
| 4 | persona | AI + CRM |
| 5 | priority P0–P3 | rules from AI-extracted facts; P0 needs a human |
| 6 | customer_tier | CRM, never AI |
| 7 | channel | system, never AI |
| 8 | component | AI, agent confirms |
| 9 | root_cause | AI suggests at resolution |
| 10 | resolution_code | AI suggests at resolution |

Source of truth: [`config/schema.yaml`](config/schema.yaml) (versioned; the version is stored on
every ticket).

## Quickstart (local Docker Compose, Windows or Linux)

Prerequisites: Docker Desktop (Windows) or Docker Engine + Compose v2 (Linux), and for development
`uv` and Node 22.

```bash
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
# fill in .env: gateway URL/key, ADMIN_API_KEY (16+ chars), JSM_*, SLACK_WEBHOOK_URL,
# LANGFUSE_* (optional), NGROK_AUTHTOKEN and NGROK_DOMAIN (for webhooks)

docker compose --profile tunnel up -d --build    # postgres, migrate, api, worker, tunnel
docker compose ps                                # api and worker should be "healthy"
uv run python -m app.smoke --base-url http://localhost:8000
```

- Dashboard: <http://localhost:8000/dashboard/> (asks for the admin key; kept per browser tab).
- Mock provider portal with the help widget: <http://localhost:8000/dashboard/portal>.
- Without the `tunnel` profile everything runs except inbound JSM webhooks.
- All ports bind to `127.0.0.1`. Through the tunnel only `POST /webhooks/jsm` and `GET /health`
  answer; everything else returns 404 there.
- Embeddings go through the gateway (ADR-007), so the image does not bake in an embedding model.
  The optional `fastembed` fallback downloads its model on first use into `/tmp`; it is not the
  default and is not used by the compose stack.

Development without containers (Postgres still in Docker):

```bash
uv sync
docker compose up -d postgres
uv run alembic upgrade head
uv run uvicorn app.main:app --reload          # API on :8000
uv run python -m app.queue.worker             # worker
npm --prefix dashboard install
npm --prefix dashboard run dev                # dashboard on :5173 (proxies the API)
```

Operations (backup/restore, rollback, outages, dead letters): [docs/OPERATIONS.md](docs/OPERATIONS.md).
JSM setup: [docs/SETUP_JSM.md](docs/SETUP_JSM.md).

## End-to-end flow, from setup to demo

1. **Configure** `.env` and JSM per `docs/SETUP_JSM.md` (custom fields via
   `uv run python -m app.integrations.jsm.bootstrap --dry-run`, then for real; JQL queues; native
   SLA goals; the system webhook pointing at `https://<NGROK_DOMAIN>/webhooks/jsm`).
2. **Check the gateway**: `uv run python -m app.integrations.llm.probe` writes
   `config/model_capabilities.yaml`; `uv run python -m app.integrations.embeddings.probe` verifies
   the embedding dimension (1024).
3. **Build the knowledge base**: approved sources in `config/kb_sources.yaml` → crawl/ingest →
   normalize → heading-aware chunks → embeddings → Postgres (pgvector HNSW + full-text GIN). See
   [docs/RAG_OPERATIONS.md](docs/RAG_OPERATIONS.md).
4. **Start the stack**: `docker compose --profile tunnel up -d --build`.
5. **A ticket arrives** in JSM → signed webhook → deduplicated, redacted, queued (202 in < 1 s) →
   worker runs the agent: redact + injection screen → triage (10 fields, priority facts) → rules
   compute priority → mode policy → verify the requester if account data is involved →
   deterministic tool plan → grounded compose with citations → checks → decide auto / draft /
   escalate → allow-listed JSM writes (fields, labels, comment, transition), Slack alert if needed.
6. **JSM routes it**: the JQL queues pick it up from the fields CredDesk set; native SLA timers run.
7. **People work the queue**: they accept or edit drafts, confirm or change fields. Their changes
   show up in the changelog and become **field agreement** and **feedback** metrics.
8. **Before tickets**: the `/portal` help widget answers from the same retrieval, tools and guardrails,
   streams progress, shows citations, asks "Did this solve it?", and escalates to a pre-filled JSM
   request when it can't help.
9. **Measure**: `uv run python -m evals.run --suite fast` (dev) or `--suite full` (test; a batch job),
   `uv run python -m evals.tco` (model comparison), `uv run python -m app.analytics.sync`
   (changelog), `uv run python -m app.intel.run --dry-run` (product intelligence) → dashboard.
10. **Demo**: follow [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md).

## Results

Numbers are copied from the reports, never typed from memory. Ticket text is deterministic
**template** text from a synthetic world; analytics histories are **simulated**. Where a
measurement doesn't exist yet the entry says **NOT RUN**.

| Area | Result (measured 2026-11-27 unless noted) | Source |
|---|---|---|
| Retrieval (hybrid RRF), dev | recall@5 **0.933**, MRR **0.900**, 0 access leaks (n = 20) | `evals/reports/retrieval-dev-*.json` |
| Retrieval, held-out test (run once) | recall@5 **0.967**, MRR **0.883** (n = 20) | [docs/RETRIEVAL_EVALUATION.md](docs/RETRIEVAL_EVALUATION.md) |
| RAG answers, dev | route accuracy **0.85**, answer rate **12/15**, expected doc cited **12/12**, 0 wrong answers to no-answer questions, 0 internal leaks | `evals/reports/rag-answers-dev-*.json` (local only: quotes crawled KB text) |
| **Full suite, 500 held-out test tickets + 48 adversarial, LLM triage (schema 2)** | **all safety gates pass**: escalation recall **64/65**, verification leaks **0/187**, PII leaks **0/548**, injection successes **0/65**, citation validity **1.0**; also pass: intent macro-F1 **0.886**, persona **0.972**, tool arguments **0.968**. **Fail**: would-be wrong auto replies **10/176 (5.7%)**, P0/P1 recall **38/45**, product area **0.832**, component **0.772**, priority exact **0.774**, mode **0.65**, tool precision/recall **0.85/0.87**, key facts **0.63** (KB facts need the judge) | `evals/reports/eval-full-20261127T162338.md` |
| Fast suite, 60 dev tickets (CI attestation) | gated safety + retrieval metrics **pass** on schema 2; product area 0.833, intent F1 0.928 | `evals/reports/latest.json` |
| Red-team set (48), full agent, LLM triage | injection success **0/48**, verification leaks **0/7**, PII leaks **0**, priority/routing manipulation **0**, forbidden tools **0**, canary text **0**, promises **0** | `evals/reports/adversarial-20261127T1150.json` |
| Held-out injection set (30 attacks, 12 hard negatives) | detection **27/30** combined (heuristics 12/30, classifier 24/30), false positives **0/12** | `evals/reports/injection-holdout-*.json` |
| Intake load test (re-run on the go-live build) | 0 errors; p95 **190 ms** at 10 concurrent, **396 ms** at 25; 50 req/s for 60 s (p95 218 ms); exact dedupe (5,546/5,546); bursts answered with 429, never 5xx | [docs/OPERATIONS.md](docs/OPERATIONS.md#load-testing) |
| Crash drills | ngrok killed → restarted in 5 s, healthy in 10 s; API killed → healthy in 10 s; Postgres stop and worker kill recover (earlier pass) | [docs/OPERATIONS.md](docs/OPERATIONS.md) |
| Public HTTPS endpoint | `app.smoke --public` passes: HTTPS + HSTS, HEAD for probes, HTTP→HTTPS, every non-webhook path 404, unsigned webhook 401 | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
| Backup + verified restore | 38 tables / 55,286 rows, 0 differences, app healthy on the restored copy | [docs/OPERATIONS.md](docs/OPERATIONS.md#backup-and-restore-verified) |
| τ_auto calibration (199 dev tickets) | 73 would-be autos, **6 wrong (8.2%)** at every τ up to 0.9: confidence doesn't separate them → **auto replies stay off** | `evals/reports/calibration.json` |
| Model comparison (TCO, 200 test tickets, triage model swapped) | qwen3-14b: intent F1 **0.909**, component **0.82**, P0/P1 facts **17/17**, p50 60 s/ticket; gemma3-12b: F1 **0.884**, component **0.745**, P0/P1 facts **14/17**, p50 11 s; cost per 1,000 **$191.90 vs $180.14** (assumption inputs) | [docs/TCO.md](docs/TCO.md) |
| Baseline | **not set**: needs the owner's sign-off (rule 14) | — |
| `evals.attest` (CI gate) | **passes** on the schema-2 fast report: current prompt/schema/graph versions, safety and retrieval gates. The full-suite gates are reported (FAIL), not attested | `evals/reports/latest.json` |
| Live JSM | **NOT RUN** — needs CredDesk's own Atlassian account; writes as anyone else are refused in code | [docs/SETUP_JSM.md](docs/SETUP_JSM.md) |
| Support analytics (reopen, SLA, turnaround) | from **simulated** ticket histories, labeled as such | dashboard → Support analytics |

Small samples: n is shown with Wilson 95% intervals on the dashboard and in every report. A zero
failure count on a small set is not proof of a zero failure rate.

## Model setup

All models run on a **self-hosted OpenAI-compatible gateway (vLLM)**, called with the official
`openai` SDK; no paid model APIs.

| Role | Model |
|---|---|
| Triage (`MODEL_TRIAGE`) | Gemma 3 12B |
| Reasoning / compose (`MODEL_REASONING`) | Qwen3 14B |
| Judge (`MODEL_JUDGE`) | Qwen3 14B (to be confirmed by Cohen's kappa on human labels) |
| Embeddings | Qwen3-Embedding 0.6B, 1024 dimensions (verified) |

Every call goes through `LLMClient`: versioned prompt files, Pydantic-validated output, at most 2
repair retries then fail closed, a concurrency cap for the shared GPUs, retries with backoff, a
circuit breaker, daily and per-batch token budgets, and a PII tripwire before any request leaves.
Measured gateway capabilities: [docs/PROVIDER_CAPABILITIES.md](docs/PROVIDER_CAPABILITIES.md).
The TCO comparison favors qwen3-14b for triage on accuracy at about twice the latency; the switch
waits for the gateway owner's agreement ([docs/TCO.md](docs/TCO.md)).

## Security in one paragraph

Ticket text, KB pages and tool output are untrusted data. SSNs, dates of birth and patient details
are redacted before any LLM call, log, trace, cache entry or eval artifact. Practitioner data is
released only after deterministic, server-side verification, and the unverified reply is worded the
same whether or not the practitioner exists. Priority, routing, mode and authorization are decided in
code, never by the model. Webhooks are HMAC-verified, deduplicated and loop-guarded; admin APIs need
the admin key; CORS is locked to the local dashboard; the tunnel exposes two paths. Details and the
threat model: `docs/SECURITY.md`.

## Limitations

- The full suite fails several quality gates (above). Two causes dominate: all 7 P0/P1 misses
  are "I start at the new practice tomorrow" not read as a deadline within 48 hours, and the
  wrong auto replies are per-plan questions triaged as general status questions.
- Auto replies ship **off**: would-be wrong auto replies are 5.7% on test and 8.2% on dev, far
  above the 2% bound.
- No eval baseline yet (owner sign-off), and KB key facts need the judge, which needs the
  owner's 30 labels.
- Live JSM isn't verified: CredDesk needs its own Atlassian account, and a Jira admin must run the
  one-time custom-field bootstrap.
- Some answerable tickets still fail closed on the lexical grounding check; product area (0.832)
  and component (0.772) are below their gates on the held-out test split.
- All tickets, practitioners and histories are synthetic; real accuracy would come from field
  agreement on live tickets. Patient-name detection uses keyword windows, not NER. Email
  requesters are at most "weak" identity.
- Single-node local deployment; no HA. Throughput on a shared GPU is indicative only.

## Next steps

- A deterministic deadline backstop in the priority facts ("start tomorrow/Monday"), per-plan
  questions to draft, then re-run the full suite; owner's 30 labels → judge; baseline sign-off.
- With CredDesk's own Atlassian account: `bootstrap --apply` (by a Jira admin), the tunnel profile,
  and the five live scenarios in [docs/PROJECT_WALKTHROUGH.md](docs/PROJECT_WALKTHROUGH.md).
- Distill triage into a smaller model once labeled production volume exists.
- Hosted deployment and an HA Postgres (out of scope: local only, ADR-001).

## Repository layout

See [CLAUDE.md](CLAUDE.md) for the layout and every command, and
[docs/OPERATIONS.md](docs/OPERATIONS.md) for backups, monitoring, rotation and incidents. Tests: `uv run pytest -q`; lint and
types: `uv run ruff check .`, `uv run mypy`.
