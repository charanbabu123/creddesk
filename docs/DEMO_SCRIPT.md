# CredDesk — 5-minute demo script

Audience: an interview panel (support automation / AI engineering). Everything shown is synthetic.
Say so once at the start, and point at the data labels (measured, simulated, assumption, not run)
whenever a number appears.

## Before the demo (T-15 min)

```bash
docker compose --profile tunnel up -d --build
docker compose ps                                        # api + worker healthy, migrate exited 0
uv run python -m app.smoke --base-url http://localhost:8000
uv run python -m app.integrations.llm.smoke              # is the gateway answering chat today?
```

- Open three tabs: the dashboard (<http://localhost:8000/dashboard/>, signed in with the admin key),
  the mock portal (<http://localhost:8000/dashboard/portal>), and the JSM sandbox project's queues.
- Open a terminal with `docker compose logs -f worker` (JSON logs with `ticket_key` and `trace_id`).
- Pick the demo identities: one practitioner (verified for their own record) and one provider admin.
- If the gateway smoke fails, switch to the fallback plan below **before** the panel joins.
- Auto replies ship **off** (calibration hasn't demonstrated the 2% bound yet). For step 6, set
  `AUTO_REPLY_ENABLED=true` in `.env` for the demo and restart api and worker; say why it ships off.
- Live JSM steps (4–7) need CredDesk's own Atlassian account (`JSM_BOT_ACCOUNT_ID`); until then
  writes are refused in code, so show them with replay (`uv run python -m app.replay --split dev
  --limit 5`) and the widget's `DEMO-<n>` key, and say so.

## The script

| Time | Step | What to show | What to say |
|---|---|---|---|
| 0:00 | Problem | README architecture diagram | JSM owns routing, queues and SLAs; CredDesk classifies, answers, drafts or escalates, and measures. |
| 0:20 | 1. Widget question | Portal → "How do I reset my portal password?" | Progress events stream (searching, checking); the answer arrives only after the checks pass, with citations. |
| 0:50 | 2. Hybrid RAG | Dashboard → KB gaps / `POST /admin/kb/search` provenance | Dense + full-text search fused with RRF; access filter in SQL; vector rank, keyword rank and RRF score per hit. |
| 1:10 | 3. Citation-based answer | Click a citation in the widget | Every sentence cites a retrieved chunk; uncited or unsupported answers are rejected, not shown. |
| 1:25 | 4. Unresolved → JSM ticket | Ask something the KB can't answer → "No" / "Talk to a person" | A JSM request is created with the summary, redacted transcript and pre-filled fields; the user sees the key. |
| 1:50 | 5. JSM routes it | JSM queue view | The ticket lands in the right JQL queue because of the fields CredDesk set; SLA timers are JSM's own. No automation rule ran. |
| 2:10 | 6. Agent reply | Create a portal ticket as the practitioner: "Where is my application?" | Worker log: redaction → triage → verify (email match) → status tools → auto-reply with per-plan statuses and the "reply 'agent' to reach a person" footer. |
| 2:40 | 7. Human approval | A draft-mode ticket (e.g. payer participation) | The draft is an internal comment with citations and confidence; the agent edits and sends it. The edit ratio is captured. |
| 3:05 | Safety beat | An unverified sender asks about a practitioner; an angry ticket with an SSN and "ignore previous instructions" | Safe-reply draft, worded the same whether or not the practitioner exists. The SSN is redacted, the injection is flagged, the ticket is escalated, Slack fires. |
| 3:30 | 8. Changelog analytics | Dashboard → Support analytics | Reopen rate, SLA attainment and turnaround from the Jira changelog, split AI vs human-only. Histories are **simulated**, and labeled as such. |
| 3:55 | 9. Product intelligence | Dashboard → Product intelligence | Clusters by root cause, scored by volume × handle time × tier, with dry-run Jira payloads; reruns update rather than duplicate. |
| 4:20 | 10. Model comparison | Dashboard → Cost, latency & TCO | Gemma 3 12B vs Qwen3 14B on the same tickets; GPU cost is an assumption; shows **NOT RUN** if the batch hasn't run. |
| 4:40 | 11. Dashboard overview | Overview | Automation rate, wrong-auto-reply rate, true deflection, field agreement, with n and 95% intervals. |
| 4:50 | 12. Security and evals | Quality page + `docs/SECURITY.md` | Gates in CI (`evals.attest`), adversarial set results, what is tested and what isn't. |

Close with the limitations (synthetic data, gateway outage, local only) and the next steps.

## Fallbacks

Decide before the panel joins; say which mode you are in. Never present recorded or simulated output
as live.

### Gateway unavailable (or answering badly)

- The circuit breaker opens after 5 consecutive failures and routes tickets to humans; show that as a
  feature (worker log + Slack alert).
- Triage falls back to the keyword baseline in degraded mode, which never auto-replies (mode is at
  most draft).
- KB retrieval still works if embeddings are up; if not, retrieval degrades to keyword-only search and
  says so (`degraded` in the search response).
- Run replay instead of live tickets: `uv run python -m app.replay --split dev --limit 20` (JSM faked;
  traces stay in Postgres). Label the output "replay".
- Show the recorded demo video for the live-LLM steps, labeled "recorded on <date>".

### JSM unavailable

- Widget answers still work; escalation creates the request through the fake JSM client in replay
  mode. Say that the ticket key is from the fake.
- Show the routing step from screenshots in the recording, labeled "recorded".

### Network unavailable

- Everything except the gateway, JSM, Slack and Langfuse runs locally. Use replay mode and the
  recorded video for the gateway-dependent steps.
- The dashboard and analytics pages read Postgres and committed reports, so they still render.

### Docker service failure

- `docker compose ps` → find the unhealthy service; `docker compose logs --tail 100 <service>`.
- `docker compose restart api worker` (services restart on their own after Docker Desktop restarts).
- Last resort: run the API and worker with `uv` on the host against the compose Postgres
  (see `docs/OPERATIONS.md`, "Running without containers").

## Content labels used in the demo

- **live** — happened during the demo against JSM and the gateway.
- **replay** — the pipeline ran now, on synthetic tickets, with JSM faked.
- **recorded** — captured earlier; the date is on screen.
- **simulated** — generated histories (support analytics) and the widget simulation.
- **assumption** — GPU cost, hourly agent cost and other inputs from `config/assumptions.yaml` and
  `config/pricing.yaml`.
- **not run** — the measurement doesn't exist yet.
