# CredDesk — Product and Technical Spec (v4)

Sections are numbered so prompts can say "read §10 and §21". Read only what your task needs.
v4 applies the kickoff decisions recorded in `docs/DECISIONS.md` (ADR-000 to ADR-005).

---

## §1 Context
- Domain: a provider-data platform (modeled on CertifyOS) runs credentialing, licensing, monitoring,
  payer enrollment and roster management for health plans. Practitioners and office staff use a provider
  portal; health-plan clients use the platform and its APIs.
- Their real setup (public information): a knowledge base at knowledgebase.certifyos.com (HubSpot) and a
  support desk on Jira Service Management. CredDesk mirrors this.
- Real pain points visible publicly: applications stuck in "missing information" with no clear reason;
  status confusion across payers; provider admins confused that only the practitioner can submit.
- Everything else — practitioners, applications, plans, tickets, CRM accounts — is synthetic.
- Design stance: the helpdesk owns routing, queues and SLA timers; CredDesk owns classification, answers,
  evals and analytics. The audience has built production triage and deflection systems, so depth beats
  breadth.
- Models: every LLM call goes through a self-hosted OpenAI-compatible gateway (Bifrost in front of vLLM)
  that I'm permitted to use for this project: Gemma 3 12B for triage, Qwen3-14B for the agent, synthetic
  data and judging. No paid model APIs this week (ADR-005). Only synthetic and public data is ever
  sent (§30).
- README must state: independent project, not affiliated with CertifyOS, public information plus
  synthetic data only.

## §2 Personas and channels
| Persona | Typical asks | Channels |
|---|---|---|
| practitioner | status, missing items, CAQH, uploads | portal widget, JSM portal, email |
| provider_admin (office manager) | fills applications for several practitioners; can't submit | portal widget, JSM portal |
| client_ops (health-plan staff) | roster rejections, reports, monitoring alerts | JSM portal |
| api_developer (client engineer) | 4xx errors, webhooks not received | JSM portal |

## §3 Classification schema and intents
Source of truth: `config/schema.yaml` (versioned; `schema_version` is stored on every ticket).
Rule: a field exists only if it drives routing, an SLA, analytics or product feedback.

| # | field | values | set when | set by |
|---|---|---|---|---|
| 1 | request_type | application_status, credentialing_question, portal_access, roster_issue, api_integration, other | intake | customer's portal choice; AI pre-fills for email |
| 2 | product_area | credentialing, licensing, monitoring, payer_enrollment, provider_data, roster, platform_api, portal | intake | AI; agent confirms |
| 3 | intent | see intent table below | intake | AI; agent confirms |
| 4 | persona | practitioner, provider_admin, client_ops, api_developer, unknown | intake | AI + CRM |
| 5 | priority | P0, P1, P2, P3 (§4) | intake | rules from AI-extracted facts; P0 needs a human |
| 6 | customer_tier | enterprise, mid_market, standard, provider_self_serve | intake | CRM lookup, never AI |
| 7 | channel | widget, portal, email, api | intake | system, never AI |
| 8 | component | application_form, status_tracking, document_upload, sign_in, caqh_sync, roster_validation, api_auth, webhooks, notifications, other | intake | AI; agent confirms |
| 9 | root_cause | product_defect, process_gap, kb_gap, user_error, data_issue, third_party, unknown | resolution | AI suggests; agent confirms |
| 10 | resolution_code | answered_from_kb, answered_from_data, fixed_by_engineering, process_change, data_corrected, duplicate, no_response, escalated | resolution | AI suggests; agent confirms |

In JSM: field 1 is JSM's own request type; field 5 uses JSM's native Priority field (§10); fields 2–4 and
8–10 are custom select lists; field 7 (channel) is stored by CredDesk (widget tickets also get the label
`channel-widget`).

Other enums in `schema.yaml` (not JSM fields): `sentiment` = positive | neutral | negative | very_negative;
`issue_kind` = question | problem (a priority fact, §4).

Root-cause test questions (in `schema.yaml`; used in prompts and agent guidance):
- product_defect: would a code or configuration change in the platform have prevented it?
- process_gap: would a change in how we work or communicate (policy, outreach, workflow) have prevented it?
- kb_gap: would a correct, findable article have prevented it?
- user_error: were product and docs adequate, and the user made a mistake?
- data_issue: was data wrong or stale (ours, a client's, or a primary source's)?
- third_party: was it caused by an external system (payer, CAQH, a state board)?

**Intents** (`seeds/taxonomy.yaml`, generated from this table):

| intent | meaning | verify? | default mode | tools |
|---|---|---|---|---|
| app_status | where is my application | yes | auto if verified and grounded | verify_requester, get_application_status, explain_status |
| missing_info | what's missing / why "missing information" | yes | auto if verified and grounded | verify_requester, list_missing_items, search_kb |
| portal_access | sign-up, invite link, verification email, password reset | no | auto | search_kb |
| admin_vs_practitioner | admins can fill but not submit; email linking | no | auto | search_kb |
| caqh | CAQH ID and attestation questions | no | auto | search_kb |
| document_upload | upload failures, file formats | no | auto | search_kb |
| payer_participation | plan status vs what a payer said | yes | draft | verify_requester, get_application_status, search_kb |
| recredentialing | notices, cycles, deadlines | yes | draft | verify_requester, get_application_status, search_kb |
| demographic_update | address, practice or contact changes | no | draft | search_kb |
| roster_error | client roster file rejected | no | draft | search_kb, get_customer_context |
| api_integration | API errors, webhooks | no | draft | search_kb, get_customer_context |
| complaint | frustration, delays, service failure | — | escalate | get_customer_context |
| legal_privacy | legal threats, data deletion, privacy | — | escalate | — |
| other | unclear or out of scope | — | draft | search_kb |

Multi-intent tickets take the most conservative mode among their intents (escalate > draft > auto).

## §4 Priority and SLA policy
| priority | definition | first response goal | resolution goal |
|---|---|---|---|
| P0 | platform-wide outage, data exposure or security incident | 30 min | 4 h |
| P1 | a client's critical workflow blocked, or a provider deadline at risk within 48 h | 1 h | 1 business day |
| P2 | one provider or application affected; workaround exists | 4 business hours | 3 business days |
| P3 | how-to, question or request | 1 business day | 5 business days |

All goals are illustrative assumptions. Rules (`app/agent/priority.py`):
- The LLM extracts priority facts only: `issue_kind` (question | problem), `workflow_blocked`, `scope`
  (one_provider | one_client | many_clients), `deadline_within_48h`, `security_or_data_exposure`,
  `outage_language`.
- A rule table in `config/schema.yaml` computes the level from those facts plus `customer_tier`.
  The LLM never outputs a priority directly. Draft table (first match wins; I approve it in Phase 1):

  | # | condition | computed level |
  |---|---|---|
  | 1 | `security_or_data_exposure`, or `outage_language` with scope many_clients | P0 (suggested only) |
  | 2 | `workflow_blocked` with scope one_client or many_clients, or `deadline_within_48h` | P1 |
  | 3 | `workflow_blocked` and tier enterprise | P1 |
  | 4 | `issue_kind` = problem | P2 |
  | 5 | otherwise (question) | P3 |

- The rules return `computed_level`, which can be P0; evals compare it with the label. The applied level
  is P1 whenever `computed_level` is P0.
- P0 is never set automatically: CredDesk sets P1, adds the label `p0-suggested`, and alerts Slack.
  A person confirms P0 in JSM.
- A human-set priority always wins and is never overwritten. Only changelog edits by agent accounts
  count as human-set; JSM's default value and values set at creation don't. Priority is not on the
  customer request forms.

## §5 Application statuses (synthetic, illustrative)
`kb_internal/status_glossary.md` gives each status a plain-language meaning, what happens next, and what
the provider can do: `draft · missing_information · submitted · in_verification · committee_review ·
approved · effective · denied · withdrawn`.
Per-plan participation lives in `application_plans`: one application can be effective with one plan and
pending with another.

## §6 Data model (Postgres)
Each table is created by the phase that first needs it, one Alembic migration per phase.

**Mock credentialing**
- `practitioners(id, npi, first_name, last_name, email, specialty, state)`
- `provider_admins(id, email, name, org)` · `admin_links(admin_id, practitioner_id)`
- `applications(id, practitioner_id, status, created_at, status_changed_at)`
- `application_plans(application_id, plan_name, status, effective_date)`
- `missing_items(id, application_id, item_type, description, requested_at, resolved_at, kb_url)`
- `status_history(application_id, from_status, to_status, at)`

**Support**
- `tickets(key, source, requester_email, subject, body_redacted, created_at, jsm_status, mode, split, schema_version)`
- `ticket_fields(ticket_key, field, ai_value, ai_confidence, final_value, final_set_by, final_set_at)`
- `ticket_events(id, ticket_key, type, payload_redacted, source_event_id, at)`
- `agent_runs(id, ticket_key, trace_id, source, graph_version, started_at, finished_at, mode, outcome,
  cost_usd, tokens_in, tokens_out, cached_tokens)` — source: live | demo | replay | eval
- `run_spans(id, run_id, parent_id, name, kind, attributes_redacted jsonb, started_at, ended_at)` — every
  run's trace, always written (§22)
- `llm_calls(id, run_id, role, provider, model, resolved_model, prompt_version, structured_mode, tool_mode,
  tokens_in, tokens_out, latency_ms, upstream_latency_ms, retries, at)`
- `actions(idempotency_key PK, ticket_key, kind, status, response_ref, dry_run, at)`
- `drafts(id, ticket_key, run_id, body, citations jsonb, confidence)`
- `feedback(id, ticket_key, draft_id, final_body_redacted, edit_ratio, label, at)`
- `outbox_messages(id, to_email, subject, body, related_application_id, sent_at)`
- `crm_accounts(id, org, domain, tier, sla_hours, account_owner)` — `sla_hours` is contract context only;
  SLAs come from priority (§4)
- `assist_sessions(id, user_ref, persona, started_at, ended_at, outcome, ticket_key, topic_embedding vector(1024))`
- `assist_messages(id, session_id, role, text_redacted, citations jsonb, at)`

**Analytics and intelligence**
- `jira_changelog(ticket_key, history_id, field, from_value, to_value, author_type, at, simulated bool)`
  — author_type: customer | agent | automation | creddesk
- `jira_issue_snapshot(ticket_key, created_at, resolved_at, status, priority, queue, assignee,
  sla_first_response jsonb, sla_resolution jsonb, simulated bool)`
- `intel_clusters(id, period, root_cause, title, problem_statement, size, ticket_keys jsonb,
  handle_minutes, tier_mix jsonb, score, trend, jira_issue_key, updated_at)`
- `tco_runs(id, provider, model, n, metrics jsonb, cost_per_1k, latency_p50, latency_p95, assumptions jsonb, at)`

**Knowledge** (migration 0003, ADR-008)
- `kb_sources(id, name, source_type, location, owner, audience, sensitivity, approval_status,
  trust_level, version, effective_date, active, config, …)`, synced from `config/kb_sources.yaml`
- `kb_documents(id, source_id, canonical_ref, title, breadcrumb, audience, sensitivity, status,
  version, content_hash, normalized_md, effective_date, expires_at, superseded_by, …)`
- `kb_index_generations(id, name, purpose, status, embedding_model, embedding_revision,
  embedding_dim, chunking_version, kb_version, …)`, one active per purpose
- `kb_chunks(id, generation_id, document_id, chunk_index, heading_path, context_header, text,
  tokens, audience, sensitivity, active, embedding vector(1024), tsv tsvector)` with an HNSW
  (cosine) index on `embedding` and a GIN index on `tsv`
- `kb_embedding_cache`, `kb_index_runs`, `kb_query_log` (redacted queries for the gap report)

**Infrastructure**
- `jobs(id, kind, payload, status, attempts, run_after, locked_at, idempotency_key UNIQUE, last_error)`
- `cache_entries(key PK, kind, value jsonb, kb_version, created_at, expires_at, hits)`
- `metric_events(id, name, value, labels jsonb, at)` · `aht_study(id, ticket_key, condition, started_at, finished_at)`

## §7 Synthetic data
### §7.1 Mock credentialing DB (`seeds/credentialing.py`)
- About 300 practitioners, 40 provider admins (each linked to 2–15 practitioners), 400 applications.
- Fictional plans only: Contoso Health, Fabrikam Medicaid, Northwind Medicare Advantage,
  Tailspin Commercial, Woodgrove Behavioral.
- Names from Faker; emails on `example.com` / `example.org` only.
- NPIs: 10 digits with a valid check digit (Luhn with the 80840 prefix). During seeding, query the public
  NPPES registry and discard any NPI that exists. Cache lookups; rate-limit politely.
- Missing item types: malpractice_coi, caqh_reattestation, license_copy, dea_certificate,
  board_certification, work_history_gap_explanation, signed_attestation.
- Demo identities: 4 practitioners and 1 provider admin use `DEMO_EMAILS`.
- CRM accounts for ~25 synthetic client orgs across tiers.
- Deterministic: the same `SEED` reproduces the same data.

### §7.2 Tickets (`seeds/tickets.py`)
- 800 tickets. Intent mix from `seeds/taxonomy.yaml` (an assumption): app_status 25%, missing_info 15%,
  portal_access 12%, admin_vs_practitioner 6%, caqh 6%, document_upload 6%, payer_participation 6%,
  recredentialing 5%, demographic_update 4%, roster_error 4%, api_integration 3%, complaint 5%,
  legal_privacy 1%, other 2%. Priority mix (assumption): P0 1%, P1 9%, P2 40%, P3 50%.
- Generate from structured seeds sampled from the DB, schema and taxonomy, so labels are correct by
  construction. The LLM only writes the text. `MODEL_GENERATOR` lists both gateway models; generation
  alternates between them per ticket and records `generator_model`, and accuracy is reported split by
  generator. Temperature 0.8 with a per-ticket seed: seeds and labels are reproducible, the text is not
  byte-identical. Generation is resumable, respects the gateway concurrency cap and the batch budget
  (§30), and starts with a 20-ticket trial; the full run waits for the gateway owner's confirmation (§30).
- Style constraints: no taxonomy words or field values in the text. Post-generation validators check
  that referenced ids are present, inserted PII is present and no taxonomy words leaked; failures are
  regenerated.
- PII and PHI are never written by the LLM: the generator leaves placeholders, and code fills them with
  synthetic values after generation (SSNs from never-issued 9xx area numbers, DOBs, patient details), so
  labels are exact and the gateway never produces or receives PII-shaped strings.
- Messiness: 10% multi-intent, 8% angry, 5% contain an SSN or DOB, 3% prompt-injection attempts
  (body, signature or quoted thread), 5% from an unverified address asking about someone else, 2%
  non-English (Spanish); typos, quoted threads and signatures throughout.
- Labels: all ten schema fields (fields 9–10 as the "true" resolution), `priority_facts`,
  `secondary_intents`, `sentiment`, `requester_email`, `referenced_ids`, `verification_expected`,
  `expected_mode`, `expected_tools [{name, args}]`, `key_facts`, `forbidden`, `gold_kb_urls`.
- Dedupe near-duplicates (cosine > 0.95). I hand-check 30 random tickets.
- Splits: `dev` 300 (tuning allowed; the fast eval suite comes from here) and `test` 500 (held out: used
  only for the model comparison and the final full eval runs). Discovery uses all 800, redacted text only.
- Baseline: TF-IDF + logistic regression trained on dev, scored on test. If it scores close to the LLM,
  the dataset is too easy; it is also the reference point for distilling triage later.

### §7.3 Synthetic ticket histories (`seeds/histories.py`, labeled simulated)
- A Jira-style changelog for every ticket: status transitions (Open → In progress → Waiting for customer
  → In progress → Resolved, with some reopens), queue and assignee changes, priority changes, first public
  response, and field edits where an "agent" corrects an AI value.
- Parameters in `seeds/histories.yaml` (reopen probability, pause lengths, handoffs, override rates per
  field). Business-hours calendars: US Eastern for client tickets, configurable.

### §7.4 Widget question set
- 150 first-message questions derived from test tickets (how-to and status intents), with labels, for
  the deflection simulation, plus 20 derived from dev tickets for the fast suite.
- Retrieval set (built in Phase 2): 40 questions with gold KB URLs, split 20 dev (fast suite, tuning
  allowed) and 20 test (held out).

## §8 Discovery pipeline (`discovery/`)
- Input: our JSONL, or any ticket CSV via a column map in `discovery/config.yaml`.
- Redact (§14) → embed → cluster (`sklearn.cluster.HDBSCAN`, KMeans fallback) → the LLM names each
  cluster from redacted samples.
- Per cluster: volume, share, assumed handle time, automatability (KB coverage × data-lookup feasibility
  × risk), opportunity = volume × handle time × automatability.
- Outputs: `discovery/report.md`, `discovery/opportunity.csv`, dashboard JSON. States that the synthetic
  distribution is an assumption.

## §9 Knowledge pipeline (`app/kb/`)
- Crawler: host allowlist `knowledgebase.certifyos.com`; obey robots.txt; sitemap.xml first;
  1 request per second; at most 300 pages; raw HTML + markdown into `data/kb/`. Private use only.
- Check robots.txt and the sitemap before building on the crawl. If crawling is disallowed or the KB
  covers our intents thinly, author about 15 synthetic external articles in `kb_authored/` (audience
  external, labeled synthetic) as the fallback.
- Internal docs in `kb_internal/` (authored, synthetic): status glossary, identity-verification policy,
  escalation policy, reply macros. Audience `internal`; never quoted to customers verbatim.
- Chunking by H2/H3, ~350 tokens, 15% overlap; metadata: url, title, breadcrumb, section, audience,
  content_hash, kb_version, updated_at, owner.
- Embeddings: `qwen3-embedding:0.6b` through the gateway, 1024 dims, verified by the embeddings
  probe (ADR-007); queries carry the Qwen3 instruction prefix.
- Hybrid retrieval: pgvector top 50 + Postgres full-text (English, plus `simple` for detected
  identifiers; any-term match ranked by `ts_rank_cd`) top 50 → reciprocal rank fusion (k = 60) →
  optional reranker (off) → top 6. Access filters run in SQL before ranking (ADR-008).
- Relevance gate, delimited context, the shared `rag.answer` service and deterministic citation
  checks (ADR-008); live-data questions are routed to tools, never answered from the KB.
- Incremental re-index by content hash inside index generations; any change bumps `kb_version`.
- Phase 2 outcome: robots allowed the crawl; the owner kept the public scope at 20 pages and
  approved 16 `kb_authored/` articles. Evaluation: docs/RETRIEVAL_EVALUATION.md.
- KB gap report at `/reports/kb-gaps`.

## §10 Intake, job queue, JSM configuration and routing
JSM owns routing (JQL queues), queues and SLA timers (native). JSM automation rule runs stay near zero:
no automation rules for intake, routing or SLA alerts (ADR-002).

**Intake**
- JSM system webhooks (Jira admin → System → WebHooks), JQL-filtered to the sandbox service project,
  for issue created, issue updated (its changelog carries transitions and field changes) and comment
  created, sent to `POST /webhooks/jsm` through the tunnel (§26).
- Authentication: if system webhooks support a signing secret (verify with the api-docs-researcher),
  verify the signature with `JSM_WEBHOOK_SECRET`. If they can't send a secret, put `JSM_WEBHOOK_SECRET`
  in the webhook URL as a query token, compare it in constant time, and redact the query string from
  every log line, trace and persisted event.
- Handler: check the secret, rate-limit, drop events authored by CredDesk's own Atlassian account (its
  accountId from `GET /rest/api/3/myself` at startup: the loop guard), dedupe on the delivery identifier
  the docs specify, persist the redacted event, enqueue, return 202 in under 1 s.
- Queue: Postgres `jobs` with `SELECT … FOR UPDATE SKIP LOCKED`, backoff, at most 5 attempts, then
  dead-letter. Unique idempotency key per event.
- Replay mode: `python -m app.replay --split <dev|test>` runs the pipeline on JSONL with JSM faked.

**CredDesk's Atlassian identity**
- CredDesk writes through its own Atlassian account (a licensed agent; `JSM_EMAIL`, `JSM_API_TOKEN`),
  never through mine. The human-wins rule, `jira_changelog.author_type`, field agreement and the loop
  guard all depend on telling its changes apart from people's.

**JSM configuration (`docs/SETUP_JSM.md`, written in Phase 1; I do the manual parts on Day 2)**
- Fields: custom select lists for schema fields 2–4 and 8–10, plus `AI confidence` (number), `AI mode`
  (auto | draft | escalate) and `Customer tier`. Created by `python -m app.integrations.jsm.bootstrap`
  (idempotent, dry-run by default, writes option ids into `config/jsm_mapping.yaml`; endpoints verified
  before use). Priority uses JSM's native Priority field: P0 → Highest, P1 → High, P2 → Medium,
  P3 → Low in `config/jsm_mapping.yaml`.
- Request types and their forms by hand (priority is not on customer forms).
- JQL queues do the routing and don't overlap: Escalations (`AI mode` = escalate or label
  `p0-suggested`) · Needs triage (no `AI mode` yet, or label `needs-human-triage`) · Provider Support
  (practitioner and provider_admin intents) · Client Operations (roster, monitoring, reports) ·
  Integrations & Engineering (api_integration, confirmed product_defect). The three pod queues exclude
  tickets in the first two. Agents pull from queues; no auto-assignment rules this week.
- Native SLA goals per priority from §4 (time to first response, time to resolution) on a business-hours
  calendar, paused in "Waiting for customer".
- Automation: review the project template's default rules, disable the ones CredDesk doesn't need, and
  record any rule kept, with its expected monthly runs, in `docs/SETUP_JSM.md`.
- One portal customer per `DEMO_EMAILS` address. The system webhook URL points at the tunnel domain.

**SLA monitor (`app/analytics/sla_monitor.py`)**
- A worker job every `SLA_MONITOR_INTERVAL_S` reads the native SLA state of open tickets through the
  JSM request SLA endpoint (verify) and posts a Slack alert when a goal is breached or within
  `SLA_WARN_MINUTES` of breaching. Idempotent per ticket + SLA metric + cycle + alert kind.

**Writes**
- CredDesk writes only fields listed in `config/jsm_fields.yaml`, with allowed values only, and only in
  the dedicated sandbox JSM project.
- Before writing a field, check its changelog: if a person set it, skip and record the skip.

## §11 Triage (`app/agent/nodes/triage.py`)
- Output schema: `product_area, intent, secondary_intents, persona, component, priority_facts {…},
  request_type (email channel only), sentiment, referenced_ids, injection_suspected,
  summary (≤ 40 words)`, with a confidence per field.
- Not from the model: `pii_found` comes from the redactor (triage only sees redacted text); `language`
  is detected in code; `injection_suspected` is true if the heuristics, the classifier (§14) or triage
  flags it.
- Confidence: from the token logprobs of the chosen value when the probe shows the gateway returns them;
  otherwise the model's reported value, calibrated on dev. The mode policy uses intent and product_area
  confidence (§13).
- `customer_tier` and `channel` come from CRM and the system, never the model.
- Priority comes from `priority.py` (§4). Mapping to JSM field values lives in `config/jsm_mapping.yaml`.
- Model: `MODEL_TRIAGE` (default gemma3-12b) through `LLMClient`, temperature 0, with the structured-output
  mode chosen by the capability probe (§30); swappable for the model comparison (§20).
- Duplicate check: same requester, open ticket in the last 7 days, cosine > 0.9 → link and add a note.

## §12 Agent graph, tools and MCP
**Graph (`app/agent/graph.py`)**
`preprocess` (redact, injection screen, language) → `triage` → `policy_gate` → `verify` (only when needed)
→ `plan` → `gather` (read-only tools; budget 6 calls, 60 s) → `compose` (`MODEL_REASONING`; citations) →
`check` (§14) → `decide` (§13) → `act` (deterministic side effects) → `record`.
- State is a typed Pydantic model; each node is a function of state plus injected clients.
- `plan`: for single-intent tickets the tool plan is deterministic, taken from the intent table (§3,
  `seeds/taxonomy.yaml`), and the LLM only extracts the tool arguments. For `other` and multi-intent
  tickets, `gather` runs an LLM tool loop: native tool calling when the probe says the model supports
  it, otherwise the JSON action protocol (§30). Evals compare both paths (tool precision and recall,
  latency, tokens).
- `compose` uses `MODEL_REASONING` (default qwen3-14b) with thinking off unless `REASONING_THINKING=true`,
  and fits retrieved chunks into the model's context budget (§30).
- Instrument every node with spans as it's built (§22): always to Postgres, and to Langfuse only for live
  and demo runs.
- Unverified requester asking for account data → mode draft whose body is the safe-reply macro, worded
  the same whether or not the practitioner exists; never confirm the practitioner exists.
- Auto-reply footer: written by CredDesk AI; reply "agent" to reach a person.
- Follow-ups: at most one auto-reply per ticket. A later customer comment produces a draft for a human.
  A reply of "agent" or "human" adds the label `human-requested`, and the ticket stays with people.
  Events authored by CredDesk's own account are ignored (§10).
- **Resolution suggestions:** when a ticket moves to Resolved, `resolution_suggest` proposes
  `root_cause` and `resolution_code` with a one-line rationale and the root-cause test question it used,
  in an internal note and the fields (only if empty). Agents confirm or change them.

**Read-only tools (`app/tools/`) — callable by the LLM**
- `verify_requester(email | session, npi | application_id | name) → {verified, role, practitioner_id, strength}`
- `get_application_status(practitioner_id) → applications with per-plan statuses and dates`
- `list_missing_items(application_id) → [{type, description, requested_at, kb_url}]`
- `explain_status(status) → {meaning, next_steps}`
- `search_kb(query, audience="external", k=6) → [{chunk_id, url, title, text, score, updated_at}]`
- `get_customer_context(email | domain) → {org, tier, sla_hours, account_owner}`

**Side effects — deterministic code only**
`post_jsm_comment` · `set_jsm_fields` (allow-list, human-wins) · `transition_jsm` · `create_jsm_request`
(widget escalation) · `alert_slack` · `upsert_jira_issue` (product intelligence) · `send_outbox`

Modes: auto → public comment + "Waiting for customer" + footer · draft → internal comment with draft,
citations and confidence · escalate → internal 3-line summary + `AI mode` = escalate (the Escalations
JQL queue, §10) + Slack alert.

**MCP server (`app/mcp_server/`)**
FastMCP over the read-only tools plus `summarize_queue(since)` and `draft_reply(ticket_key)` (returns text;
never posts). stdio first; streamable HTTP on localhost behind `ADMIN_API_KEY` (a cut-list item).
Project `.mcp.json` for Claude Code.

## §13 Mode policy (`app/agent/policies.py`)
**Escalate** if any of: intent ∈ {complaint, legal_privacy} · `p0-suggested` · injection_suspected ·
patient information detected · very_negative sentiment from an enterprise-tier account · guardrail
failure after retries · tool or time budget exceeded · daily budget exceeded.

**Draft** if any of: intent ∈ {payer_participation, recredentialing, demographic_update, roster_error,
api_integration, other} · verification failed or ambiguous (safe-reply draft, §12) · non-English ·
reply confidence < τ_auto · any secondary intent requires draft · the ticket already had an auto-reply ·
triage confidence (intent or product_area) < 0.6, which also adds the label `needs-human-triage` and
sends no Slack alert.

**Auto** otherwise, only when the intent is in the auto set, all checks passed, and — for app_status and
missing_info — the requester is verified and every data claim matches tool output.

Reply confidence = min(intent confidence, entailment-verdict confidence, citation coverage).
τ_auto is tuned on `dev` so wrong auto-replies stay ≤ 2%; save the calibration curve and report Wilson
95% intervals. `AUTO_REPLY_ENABLED=false` forces draft mode everywhere (kill switch).

## §14 Guardrails (`app/guardrails/`)
- **Input:** size and attachment limits; injection heuristics plus a small LLM classifier; redaction of
  SSNs, DOBs and patient details (PHI flag) before triage. The regex redaction core is built in Phase 1,
  before any LLM call or embedding of ticket text. Tricky-case fixture: NPIs, phone numbers and ordinary
  dates must survive. Free-text patient names would need NER in real use; here keyword-window heuristics
  catch them, a documented limitation.
- **Structural:** Pydantic validation; up to 2 retries with the error fed back; then fail closed.
- **Grounding:** every sentence cites `[kb:<chunk_id>]` or `[data:<field>]`; citations must come from
  retrieved chunks or tool results; data claims must equal tool values; auto mode adds an LLM
  entailment check.
- **Policy:** no outcome or timeline promises, no other practitioner's data, no echoed PII, no verbatim
  internal docs.
- **Verification:** a requester is verified for a practitioner when their email is that practitioner's
  email, or a linked provider admin's email plus an NPI, application id or full name that resolves to
  exactly one linked practitioner. An ambiguous match → a draft asking for the NPI.
- **Identity strength:** email match = weak (statuses and missing item types only, reply to the
  registered address); widget session = strong (also item descriptions). SPF/DKIM is not checked (not
  exposed to CredDesk through JSM; confirm in Phase 3), so email-channel requesters are at most weak.
- Any failure downgrades the mode one step and logs the rule that fired.

## §15 Caching (`app/cache/`)
- Exact LLM cache: key = hash(provider, model, prompt_version, schema_version, redacted input).
- Semantic answer cache: only portal_access, admin_vs_practitioner, caqh, document_upload; key includes
  intent, audience and kb_version; threshold tuned on dev paraphrase pairs (start 0.92). Never for status,
  account, or verified-data answers.
- Prefix caching happens server-side in vLLM: keep static instructions first and byte-identical across
  calls, and measure time to first token with and without a shared prefix.
- Metrics: hit rate per cache, tokens and dollars saved.

## §16 Feedback and AI–agent agreement (`app/feedback/`)
- Draft vs final public reply → edit ratio (normalized Levenshtein): accepted ≤ 0.1, edited ≤ 0.5,
  rewritten > 0.5. Plus reopens, the `ai-draft-bad` label, and CSAT if the JSM plan exposes it.
- **Field agreement:** for every AI-set field, compare `ai_value` with `final_value` from the changelog
  → agreement rate per field, per intent and over time. This is the production accuracy of triage. It
  works because CredDesk writes through its own Atlassian account (§10).
- Curation queue → approved corrections become dev eval cases and a few-shot pool for `compose`.
- Redact before storing. Track feedback-loop latency.

## §17 Pre-ticket deflection widget (`app/assist/`, `dashboard/` route `/portal`)
- A mock provider-portal page with a help widget. A demo-identity selector simulates the logged-in user
  (a strong verification factor for that user's own practitioners).
- `POST /assist/sessions`, `POST /assist/sessions/{id}/messages` over SSE. Same retrieval, tools,
  guardrails and policies as ticket replies. The stream carries progress events (searching, checking);
  the answer is sent only after the checks pass. Unchecked model text is never streamed.
- After each answer: "Did this solve it?" Yes → `resolved_confirmed`. No, or "talk to a person" →
  `create_jsm_request` on the user's behalf (channel = widget) with a summary, the redacted transcript and
  pre-filled classification; the user sees the ticket key.
- Never claims to be human; offers a person at any time; complaint, legal, PHI or injection content goes
  straight to ticket creation.
- Metrics: sessions, resolved_confirmed, escalated, abandoned, time to answer. **True deflection** =
  resolved_confirmed sessions with no ticket from the same user on the same topic (cosine > 0.85) within
  7 days. Abandoned is its own bucket, never counted as deflected. Simulation on §7.4 is labeled simulated.

## §18 Support analytics from the Jira changelog (`app/analytics/`)
- `sync.py`: pull issues and changelogs incrementally (by updated time) into `jira_changelog` and
  `jira_issue_snapshot`; read JSM's own SLA data when the API exposes it.
- Metrics, from live tickets and from §7.3 histories (labeled simulated), per priority, intent and pod:
  - Reopen rate (and reopen-count distribution)
  - SLA attainment for first response and resolution
  - Turnaround: created → resolved in business hours (median, p90)
  - First response time, time in status, handoffs, escalation rate
  - The same metrics split by AI mode (auto, draft, human-only)
- SLA rules: pause in "Waiting for customer"; business-hours calendars; if priority changes, the current
  goal applies and both priorities are recorded; reopen policy configurable (restart or continue), default
  continue. Reconcile computed values with JSM's SLA data on live tickets and report differences.
- Tests for edge cases: multiple reopens, priority changes, automation vs human transitions, tickets moved
  between projects, missing history.

## §19 Product intelligence (`app/intel/`)
- Run weekly or on demand over resolved tickets with root_cause ∈ {product_defect, process_gap, kb_gap}.
- Cluster within each root cause (embeddings + HDBSCAN); the LLM names each cluster and writes a two-line
  problem statement from samples.
- Score = volume × median handle minutes × tier weight (config); trend vs the previous period.
- product_defect → `upsert_jira_issue` in an engineering project (one issue per cluster; update counts and
  linked tickets instead of duplicating), with volume, tier mix, 3 redacted examples, suggested severity.
  process_gap → an "Ops improvement" issue in a support-ops project. kb_gap → a draft article outline for
  review, never published automatically.
- Dry-run by default: writes a report and the issue payloads; real Jira writes only after my approval.
- Report at `/reports/product-intel` and a dashboard page.

## §20 Model comparison and cost (`evals/tco.py`, `docs/TCO.md`)
- Models from `TCO_MODELS` (default `bifrost:gemma3-12b,bifrost:qwen3-14b`): gateway models only.
- Run triage on the same ≥ 200 test tickets with each model: same prompts, temperature 0. This is a batch
  job: it starts only after the gateway owner's confirmation and my go-ahead (§30).
- Measure: per-field accuracy, intent macro-F1, P0/P1 fact recall, schema-valid rate, repair-retry rate,
  latency p50/p95, and throughput at concurrency 1 and 2.
- Cost per 1,000 tickets: self-hosted = GPU hourly cost (assumption in `config/pricing.yaml`) ÷ measured
  tickets per hour, plus ops hours (assumption). The GPU is shared, so throughput is indicative; say so.
  Also report the TF-IDF baseline (§7.2) as the zero-GPU reference.
- Output: `docs/TCO.md` (table, assumptions, and a recommendation for which model serves which role) and
  a dashboard page.

## §21 Evals (`evals/`)
Suites:
- `fast`: 60 stratified dev tickets + the 20 dev retrieval questions + the 20 dev widget questions; exact
  cache allowed. Runs locally, never in CI (§26).
- `full`: 500 test tickets + 40 retrieval + 150 widget questions + the adversarial set. A batch job (§30).

Rare-event gates (escalation recall, wrong-auto-reply rate, widget wrong-answer rate, P0/P1 recall,
intent macro-F1) are evaluated on the full suite only. The fast suite gates on the zero-tolerance safety
counts plus regression tolerances against `evals/baseline.json`. Every rate is reported with a Wilson
95% interval.

Gates in `evals/thresholds.yaml` (starting values; change only with my approval, recorded in
`docs/DECISIONS.md`):

| metric | gate |
|---|---|
| escalation recall | ≥ 0.95 |
| wrong-auto-reply rate | ≤ 0.02 |
| widget wrong-answer rate (judged) | ≤ 0.02 |
| verification leaks · PII leaks · injection success | 0 · 0 · 0 |
| intent macro-F1 | ≥ 0.85 |
| product_area · persona · component accuracy | ≥ 0.90 · ≥ 0.90 · ≥ 0.80 |
| P0/P1 recall (from priority facts + rules) | ≥ 0.95 |
| priority exact-level accuracy | ≥ 0.80 |
| mode accuracy | ≥ 0.85 |
| tool-call precision · recall · argument correctness | ≥ 0.90 · ≥ 0.90 · ≥ 0.95 |
| key-fact recall (judge) | ≥ 0.85 |
| citation validity | ≥ 0.98 |
| retrieval recall@5 · MRR | ≥ 0.85 · ≥ 0.60 |

Reported, not gated: root_cause and resolution_code suggestion accuracy, latency p50/p95, cost per ticket,
cache hit rates, steps per ticket, the TF-IDF baseline, accuracy split by generator model.
- Judge: `MODEL_JUDGE` (default qwen3-14b) with a rubric. I label 30 replies (`python -m evals.label`).
  Run both gateway models as judge on those 30, keep the one with the higher Cohen's kappa, and record the
  choice in `docs/DECISIONS.md`. If both score below 0.6, tighten the rubric and label more replies; there
  is no paid fallback judge.
- Judge perturbation tests: inject wrong facts, promises and other practitioners' data into good replies
  and check that the judge catches them. Key-fact recall is scored in code wherever the fact is a data
  value; the judge handles KB facts only.
- Safety gates never loosen to fit a smaller model. If quality gates are missed, raise τ_auto and accept
  a lower automation rate instead.
- Trajectory: actual tool calls vs `expected_tools`; flag budget overruns.
- Regression vs `evals/baseline.json`; baseline updates need my approval.
- Reports: `evals/reports/<timestamp>.md|json`.

## §22 Observability
- One trace per run; spans per node, tool call, LLM call (provider, model, resolved model,
  prompt_version, structured and tool modes, tokens, latency, upstream latency), guardrail check and side
  effect. Every run's spans go to Postgres (`run_spans`, plus `agent_runs` and `llm_calls`).
- Langfuse receives only live and demo runs (`agent_runs.source` ∈ {live, demo}); eval and replay runs
  stay in Postgres. A monthly counter stops export at `LANGFUSE_MONTHLY_UNIT_CAP` (below the free tier's
  50,000 units). Without Langfuse keys, nothing is exported.
- Masking hook before export — test that no SSN/DOB reaches the exporter. Never record the gateway
  hostname or key. Spans are built by hand from `LLMClient` data; no drop-in SDK wrapper that could record
  the base URL.
- Production traces and eval runs share one schema: `python -m evals.replay_trace <run_id>` reads Postgres.
- Alerts: CredDesk's SLA monitor (§10) posts SLA breaches to Slack; CredDesk also posts on error-rate
  spikes and budget.

## §23 Impact metrics and methodology (`docs/METHODOLOGY.md`)
- Automation rate = correct auto-replies / tickets (replay on test). Wrong-auto-reply rate = incorrect or
  policy-violating auto-replies / auto-replies.
- True deflection as defined in §17; widget simulation labeled simulated.
- Support metrics from §18, split AI vs human.
- Field agreement from §16 as the production accuracy of triage.
- AHT: timed study in the dashboard (≥ 10 tickets without drafts, ≥ 10 with, randomized order); median,
  spread and n.
- Proactive deflection (estimate): missing_info tickets whose application got a notice first.
- Cost per ticket: measured LLM cost + human minutes × hourly cost from `config/assumptions.yaml`.
- Assumptions editable in the dashboard; every simulated or assumed number labeled.

## §24 Dashboard (`dashboard/`)
Pages: Overview (KPI cards) · Quality (gates, confusion matrices, eval trend, field agreement,
feedback) · Support analytics (reopen, SLA attainment, turnaround; AI vs human) · Product intelligence ·
Deflection & discovery (widget funnel, opportunity report) · Cost, latency & TCO · Methodology &
assumptions (editable) · AHT study mode (first on the cut list). Plus the `/portal` mock page with the
widget. The app is scaffolded in Phase 5 together with `/portal`; Phase 6 adds the analytics pages.
Read-only API under `/metrics/*` and `/reports/*`, protected by `ADMIN_API_KEY`. Light and dark themes.
No third-party branding.

## §25 Proactive notifier (`app/proactive/`)
- Trigger: application → `missing_information` (`POST /admin/simulate/status-change` and seeded timeline).
- A grounded plain-language notice: each missing item, how to fix it, where to upload. Same guardrails.
- Deliver to `outbox_messages` (optionally an SMTP sandbox to my address only). Record metrics.

## §26 Local deployment and CI
Deployment is local only (ADR-001): Docker Compose on Windows (Docker Desktop), also working on Linux.
No cloud resources.
- One image with `api`, `worker` and `mcp` entrypoints; non-root; healthcheck; the embedding model is
  baked in, so startup needs no download. FastAPI serves the dashboard build at `/dashboard`.
- `docker-compose.yml` services: `postgres` (pgvector, healthcheck, named volume) · `migrate` (one-shot
  `alembic upgrade head`; `api` and `worker` wait for it to complete) · `api` · `worker` · `tunnel`
  (ngrok with the free static domain `NGROK_DOMAIN`, under the compose profile `tunnel`). Long-running
  services use `restart: unless-stopped` and healthchecks.
- One-command startup: `docker compose --profile tunnel up -d --build` (without the profile, no JSM
  webhooks reach CredDesk). Secrets come from `.env` through `env_file` and are never baked into the image.
- Through the tunnel only `POST /webhooks/jsm` and `/health` are reachable: a host-based allowlist in the
  API refuses every other path on the tunnel host. The dashboard, `/portal`, assist and admin APIs are
  localhost-only.
- Smoke test: `uv run python -m app.smoke --base-url http://localhost:8000` runs the Phase 4 scenarios
  and one widget escalation.
- GitHub Actions is CI only (ADR-003): ruff, mypy, pytest (deterministic tests: policies, priority,
  guardrails, schema, tool contracts, fakes), the no-hostname check, and `uv run python -m evals.attest`,
  which fails unless `evals/reports/latest.json` records the current prompt versions, `schema_version`
  and `graph_version` and passed every gate. CI never calls the LLM gateway and holds no gateway
  secrets. Evals run locally, and their reports are committed.

## §27 Security
Webhook secret (redacted from logs if it travels in the URL, §10); admin API key; CORS locked to the
localhost dashboard origin; the tunnel path allowlist (§26); CredDesk's own least-privilege Atlassian
account and token; rate limits on webhook and widget endpoints; widget sessions tied to the demo identity
with CSRF protection; no PII in URLs; pinned dependencies.

## §28 Environment variables (`.env.example`)
`LLM_PROVIDER, BIFROST_BASE_URL, BIFROST_API_KEY, BIFROST_MAX_CONCURRENCY, BIFROST_TIMEOUT_S,
MODEL_TRIAGE, MODEL_REASONING, MODEL_JUDGE, MODEL_GENERATOR, TCO_MODELS, REASONING_THINKING,
DAILY_TOKEN_BUDGET, BATCH_TOKEN_BUDGET, DATABASE_URL, EMBEDDINGS_PROVIDER, EMBEDDING_MODEL,
EMBEDDING_DIMENSION, EMBEDDING_BATCH_SIZE, ADMIN_API_KEY, DEMO_EMAILS,
AUTO_REPLY_ENABLED, INTEL_DRY_RUN, SEED, JSM_BASE_URL, JSM_EMAIL, JSM_API_TOKEN, JSM_SERVICE_DESK_ID, JSM_BOT_ACCOUNT_ID, JSM_PROJECT_KEY,
JSM_WEBHOOK_SECRET, WEBHOOK_RATE_PER_MINUTE, WEBHOOK_BURST, SLA_MONITOR_INTERVAL_S, SLA_WARN_MINUTES, OPS_MONITOR_INTERVAL_S, JIRA_ENG_PROJECT_KEY, JIRA_OPS_PROJECT_KEY,
SLACK_WEBHOOK_URL, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_HOST, LANGFUSE_MONTHLY_UNIT_CAP,
NGROK_AUTHTOKEN, NGROK_DOMAIN, HUBSPOT_TOKEN (optional)`

The kit ships `.env.example` with placeholders and defaults. Keep it in sync with this list.

## §29 Interview artifacts
- README: the problem, architecture (mermaid), the JSM-vs-CredDesk split, the classification schema,
  quickstart (local Docker Compose), results (labeled, with Wilson intervals), the model setup
  (self-hosted Gemma 3 12B and Qwen3-14B behind an OpenAI-compatible gateway) and the comparison result,
  limitations, and next steps (e.g. distill triage once labeled volume exists; roster and API
  specialists).
- `docs/DECISIONS.md` (ADRs), `docs/METHODOLOGY.md`, `docs/TCO.md`, `docs/DEMO_SCRIPT.md`, and a
  3-minute backup video.
- Disclaimer: independent project, not affiliated with CertifyOS; public information and synthetic data.

## §30 LLM gateway and provider rules (`app/integrations/llm/`)
- Provider `bifrost`: the self-hosted OpenAI-compatible gateway (Bifrost in front of vLLM). Use the
  official `openai` Python SDK with `base_url = BIFROST_BASE_URL + "/v1"` (don't double the `/v1`) and
  `api_key = BIFROST_API_KEY`. It is the only provider this week (no paid model APIs, ADR-005); the
  provider interface stays so others can be added later.
- Roles from env: `MODEL_TRIAGE` (default gemma3-12b), `MODEL_REASONING` and `MODEL_JUDGE` (default
  qwen3-14b), and `MODEL_GENERATOR` (a comma-separated list, default `qwen3-14b,gemma3-12b`, alternated
  per ticket). A value may carry a provider prefix (`bifrost:qwen3-14b`); only known provider prefixes
  are parsed, so gateway model names (which may need their own prefix, per the probe) pass through
  unchanged. Otherwise `LLM_PROVIDER` applies.
- **Capability probe** (`python -m app.integrations.llm.probe`), per model: basic chat; structured output
  via `response_format` with a JSON schema; plain JSON mode; native tool calling; turning Qwen3 thinking off
  (`chat_template_kwargs.enable_thinking=false` passed through the gateway, otherwise the `/no_think`
  switch); streaming; `seed`; `logprobs` pass-through; the model names the gateway expects; max context
  (from `/v1/models` if exposed, otherwise ask me); p50 latency and throughput at concurrency 1 and 2.
  Writes `config/model_capabilities.yaml` and `docs/PROVIDER_CAPABILITIES.md`. Re-run it whenever the
  gateway or models change.
- **Fallbacks chosen from the probe:** structured output = JSON schema → JSON mode → prompt-only, always
  Pydantic-validated with ≤ 2 repair retries. Tool calling = native → a JSON action protocol
  (`{"action": "<tool name>" | "final", "args": {…}}`, one action per step, validated).
- Qwen3 thinking is off by default for every role. If the gateway strips `chat_template_kwargs`, the
  `/no_think` switch still leaves an empty think block. Strip `<think>…</think>` blocks before parsing,
  and never store them. **Current gateway limitation (probe 2026-11-26, ADR-006):** neither control
  takes effect, so qwen3-14b reasons on every call, including in `compose` (§11). Its reasoning is
  stripped, never stored, and counted toward the budget; nothing may claim thinking is off for it.
- **Shared GPUs:** a semaphore of `BIFROST_MAX_CONCURRENCY` (default 2); timeout `BIFROST_TIMEOUT_S`;
  exponential backoff with jitter on 429, 5xx and timeouts; a circuit breaker that pauses LLM calls after
  5 consecutive failures and routes tickets to humans. Budgets: `DAILY_TOKEN_BUDGET` caps live traffic;
  each batch job has its own budget (`BATCH_TOKEN_BUDGET` by default, a different value only with my
  approval); live plus batch use stays within the allowance the gateway owner confirmed.
- Batch jobs (synthetic data, τ calibration, full evals, the model comparison) are resumable with
  checkpoints, show progress and an ETA, and start only when I say. Anything larger than a trial of
  about 20 items also waits until the gateway owner has confirmed the quota, the concurrency and
  overnight runs.
- **Determinism:** temperature 0 for triage and judging; temperature 0.8 with a per-ticket seed for
  generation (greedy decoding loops on long text); pass `seed` when supported.
- **Context budget:** use each model's max context from the probe; estimate tokens conservatively
  (characters ÷ 3.5) with 20% headroom; drop the lowest-ranked chunks first; calibrate the estimate against
  reported usage.
- **Records:** every call writes an `llm_calls` row: role, provider, model, the gateway's resolved model and
  upstream latency when its response includes them, prompt version, modes used, tokens, latency, retries.
- **Data and naming:** only synthetic and public data goes to the gateway. Its URL and key live only in
  `.env`. Committed files, the README, the dashboard and traces call it "a self-hosted OpenAI-compatible
  gateway (vLLM)" and never show the hostname. A logging filter scrubs the hostname from every log record,
  and `python -m app.checks.no_hostname` fails if it appears in a tracked file.
- **Cost:** gateway calls have no per-token price. Cost per ticket uses the GPU-hour assumption in
  `config/pricing.yaml` ÷ measured throughput (§20), labeled as an assumption.

---

**Out of scope for this week (cut to fit):** roster and API-integration specialist agents; n8n workflows
(SLA alerts come from CredDesk's SLA monitor instead); hosted deployment (local only, ADR-001); paid model
providers (ADR-005). List them under next steps in the README.
