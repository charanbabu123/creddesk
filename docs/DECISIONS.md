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
| R23 | Qwen3 settings | Thinking off by default; generator temperature 0.8 with a per-ticket seed. |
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

**Alternatives considered.** A Redis or in-process-only semaphore (no cross-process cap, or another
service to run); a separate budget table (duplicates `llm_calls`); a hostname check that needs the
gateway URL in CI (would put a secret in GitHub); the Langfuse Python SDK (could record the base
URL, ADR-004); pinning openai 1.x to keep respx (an old SDK for a test convenience).

**Consequences.** Budgets and concurrency hold across API and workers without new services.
Budget pre-checks under-estimate qwen3 calls because it ignores `max_tokens`; the ledger still
records real usage, and the owner has been asked about forwarding the cap. The capability probe
must be re-run when the gateway changes; its results drive structured, tool and thinking modes.
