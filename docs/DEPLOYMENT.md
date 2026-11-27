# Deployment (production = local Docker Compose behind an HTTPS tunnel)

CredDesk's production target is the owner's host running Docker Compose (ADR-001, CLAUDE.md rule
19: no cloud deployment). The only public surface is an ngrok static domain (`NGROK_DOMAIN`) that
terminates TLS and forwards to the API. Everything else (dashboard, `/portal`, widget, admin,
metrics, reports, MCP) is reachable on the host's loopback only. Day-to-day operations, backups,
monitoring and incident handling are in [OPERATIONS.md](OPERATIONS.md).

## Topology

```
Jira Service Management ──HTTPS──▶ ngrok edge (TLS, static domain)
                                        │  agent connection (outbound from the host)
                                        ▼
                               tunnel container (ngrok agent, read-only, no published port)
                                        │  api service, port 8000 (compose network)
                                        ▼
 browser on the host ──127.0.0.1:8000──▶ api (uvicorn, uid 10001, read-only root)
                                        │  tunnel guard: on the public host only
                                        │  POST /webhooks/jsm and GET|HEAD /health answer
                                        ▼
                                  postgres 16 + pgvector (127.0.0.1:5432 only)
                                        ▲
                                     worker (job queue, agent, ops monitor, SLA monitor)
                                        │
                                        ▼
                    self-hosted OpenAI-compatible gateway (vLLM) · JSM REST · Slack · Langfuse
```

| Service | Image | Exposure | Health |
|---|---|---|---|
| postgres | `pgvector/pgvector:0.8.7-pg16` | 127.0.0.1/::1:5432 | `pg_isready` |
| migrate | `creddesk:local` (one-shot) | none | exits 0 |
| api | `creddesk:local` | 127.0.0.1:8000; public via tunnel (2 routes) | `GET /health` |
| worker | `creddesk:local` | none | process + DB check |
| tunnel | `ngrok/ngrok:3.30.0-alpine` | public HTTPS on `NGROK_DOMAIN` | agent reports an https URL |

## HTTPS, domain and reverse proxy

- **TLS** ends at the ngrok edge with ngrok's certificate for the static domain. Plain HTTP on
  the domain gets a 307 redirect to HTTPS (measured).
- **HSTS**: the API adds `Strict-Transport-Security: max-age=31536000` to every response on the
  public host (not on localhost).
- **Reverse proxy**: the ngrok agent is the reverse proxy. uvicorn trusts `X-Forwarded-*` only
  from private compose addresses (`--forwarded-allow-ips` = loopback + RFC 1918), so the client
  address used for rate limiting is the first public hop, not a caller-supplied header.
- **Path allowlist**: `app/core/tunnel.py` answers only `POST /webhooks/jsm` and `GET|HEAD
  /health` on the public host; every other path and method is a bare 404.
- **Webhook authentication**: HMAC-SHA256 (`JSM_WEBHOOK_SECRET`) checked before any work; 512 KB
  body cap; per-client rate limit (`WEBHOOK_RATE_PER_MINUTE`, `WEBHOOK_BURST`); delivery-id
  dedupe; events from projects other than `JSM_PROJECT_KEY` ignored.
- **ngrok inspector** binds to the tunnel container's loopback (`127.0.0.1:4040`), so captured
  webhook bodies are not browsable from the compose network.
- **Custom domain**: a paid ngrok plan (or another tunnel) could serve a domain you own; that
  spends money and needs the owner's approval (rule 14). Nothing else changes: set
  `NGROK_DOMAIN`.

## Environment

All configuration is in `.env` (gitignored; template `.env.example`). Production needs:

| Group | Variables | Notes |
|---|---|---|
| Gateway | `LLM_PROVIDER=bifrost`, `BIFROST_BASE_URL`, `BIFROST_API_KEY`, `BIFROST_MAX_CONCURRENCY`, `MODEL_*` | probe after any change |
| Embeddings | `EMBEDDINGS_PROVIDER=bifrost` | compose forces `bifrost` for api/worker |
| Budgets | `DAILY_TOKEN_BUDGET`, `BATCH_TOKEN_BUDGET` | stop + route to humans + alert when hit |
| App | `ADMIN_API_KEY` (16+ chars), `DEMO_EMAILS`, `AUTO_REPLY_ENABLED=false` | bare `false`, no inline comment |
| JSM | `JSM_BASE_URL`, `JSM_EMAIL`, `JSM_API_TOKEN`, `JSM_BOT_ACCOUNT_ID`, `JSM_SERVICE_DESK_ID`, `JSM_PROJECT_KEY`, `JSM_WEBHOOK_SECRET` | the token must be CredDesk's own account; writes are refused unless `/myself` matches `JSM_BOT_ACCOUNT_ID` |
| Tunnel | `NGROK_AUTHTOKEN`, `NGROK_DOMAIN` | only the authtoken reaches the tunnel container |
| Alerts/traces | `SLACK_WEBHOOK_URL`, `LANGFUSE_*` | optional; Langfuse gets live and demo runs only |

## First deployment

```bash
uv sync
docker compose --profile tunnel up -d --build      # migrate runs first; api/worker/tunnel start
docker compose --profile tunnel ps                 # postgres/api/worker/tunnel healthy, migrate exited (0)
uv run python -m app.integrations.llm.probe        # gateway capabilities (writes config/model_capabilities.yaml)
uv run python -m app.integrations.embeddings.probe # 1024 dims, revision canary
uv run python -m app.ops.monitor --schedule        # once: the worker then runs the ops monitor every 5 min
uv run python -m app.smoke --base-url http://localhost:8000 --public
```

`--public` adds the internet-facing checks: `https://NGROK_DOMAIN/health` 200 with HSTS, `HEAD
/health` 200, plain HTTP redirected to HTTPS, dashboard/portal/docs/admin 404, unsigned webhook
401.

Then, once CredDesk's own Atlassian account exists (blocked today; see PROGRESS.md):
[SETUP_JSM.md](SETUP_JSM.md) §2–13 (fields bootstrap by a Jira admin, request types, queues, SLAs,
the system webhook pointing at `https://NGROK_DOMAIN/webhooks/jsm`), then
`uv run python -m app.smoke --base-url http://localhost:8000 --public --webhook`.

## Update (deploy a new version)

```bash
git pull
uv sync
uv run python -m app.ops.backup create                 # consistent snapshot while running
docker compose --profile tunnel up -d --build          # migrate upgrades the schema first
uv run python -m app.smoke --base-url http://localhost:8000 --public
```

If a prompt or `config/schema.yaml` changed, run `uv run python -m evals.run --suite fast --run`
before the deploy (the CI attest step checks the committed report matches the code's versions).

## Rollback

```bash
uv run python -m app.ops.backup create                       # always, before touching the schema
git checkout <previous-commit>
docker compose run --rm migrate alembic downgrade <revision> # only if that commit's schema is older
docker compose --profile tunnel up -d --build
uv run python -m app.smoke --base-url http://localhost:8000 --public
```

Code and schema roll back together; an older image on a newer schema is not supported. If a
downgrade lost data, restore the backup ([OPERATIONS.md](OPERATIONS.md#backup-and-restore-verified)).
**Fast kill switches** (no rollback needed): `AUTO_REPLY_ENABLED=false` (default) and restart
api/worker; stop inbound traffic with `docker compose stop tunnel` (Jira retries deliveries).

## Scaling

- **Intake** (webhooks): one uvicorn process sustained 50 req/s with p95 470 ms and 0 errors
  (OPERATIONS.md load test). Add `--workers N` to the api command if needed; the rate limiter is
  per process.
- **Processing**: bounded by the shared gateway, not by CredDesk. Measured about 4–5 tickets per
  minute at concurrency 2. More workers (`docker compose up -d --scale worker=2`) are safe (jobs are
  claimed with `FOR UPDATE SKIP LOCKED`, side effects are idempotent) but only help if the
  gateway owner raises `BIFROST_MAX_CONCURRENCY`.
- **Batch jobs compete with live traffic** on the same gateway: during the 2026-11-27 eval runs a
  live widget answer timed out at 120 s. Run evals and replays outside demo or live hours.
- **Database**: one Postgres; vectors, full-text search and the queue share it. The ops monitor
  alerts at 5 GB.

## Monitoring and alerting

- Docker healthchecks on postgres, api, worker and tunnel; `restart: unless-stopped` restarts
  crashed containers (Docker does not restart a container that is merely unhealthy: the ops
  monitor and Slack cover that).
- Ops monitor (worker job, every 5 min): queue backlog and age, stale and dead jobs, unknown JSM
  write outcomes, gateway error rate, auto-reply spikes, database size → one Slack alert per
  failing check per hour. Also `GET /admin/ops/status` (admin key) from the API.
- Circuit breakers (gateway, embeddings), token budgets and SLA risk alert Slack.
- External uptime check: point any monitor at `https://NGROK_DOMAIN/health` (GET or HEAD).
- Traces: every run in Postgres (`agent_runs`, `run_spans`, `llm_calls`); live and demo runs also
  in Langfuse.

## Backups

`uv run python -m app.ops.backup create` daily, `prune --keep 14`, `restore-test` weekly (Windows
Task Scheduler or cron). Details and the measured restore in
[OPERATIONS.md](OPERATIONS.md#backup-and-restore-verified).

## Limits of this deployment (by design)

Single host, no high availability; the public URL depends on the host and Docker Desktop
running; ngrok free-tier limits apply; host CPU/memory/disk monitoring is the operator's.
