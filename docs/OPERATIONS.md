# Operations runbook (local deployment)

CredDesk runs locally with Docker Compose (ADR-001). Services: `postgres`, `migrate` (one-shot),
`api`, `worker`, and `tunnel` (profile `tunnel`). All app services share one image and read `.env`
through `env_file`. Commands work in PowerShell and bash unless noted.

## Start and stop

Run batch evals and replays outside live or demo hours: they share the gateway with live traffic
(a live widget answer timed out at 120 s during the 2026-11-27 eval runs).

```bash
docker compose --profile tunnel up -d --build   # build + start everything, incl. the tunnel
docker compose up -d --build api worker         # without the tunnel (no inbound JSM webhooks)
docker compose ps                               # api/worker "healthy", migrate "exited (0)"
docker compose --profile tunnel stop            # stop, keep containers and data
docker compose --profile tunnel down            # remove containers; the pgdata volume stays
```

- `restart: unless-stopped` brings postgres, api, worker and tunnel back after Docker Desktop or the
  host restarts. `migrate` runs again on every `up` and is idempotent.
- The worker stops gracefully on SIGTERM (finishes the current job; `stop_grace_period: 30s`).
  Containers run under `init: true`, so signals reach the process.
- **Never** run `docker compose down -v` unless you mean to delete the database volume.

## Health checks

| Service | Check |
|---|---|
| postgres | `pg_isready` |
| api | `GET /health` → 200 with `{"db": "ok"}` (503 when the DB is down) |
| worker | worker process alive and Postgres reachable (`docker/healthcheck.py worker`) |
| end to end | `uv run python -m app.smoke --base-url http://localhost:8000` |

## Logs

```bash
docker compose logs -f api worker               # JSON lines with ticket_key and trace_id
docker compose logs --since 30m worker | findstr /i error     # PowerShell/cmd
docker compose logs --since 30m worker | grep -i error        # bash
```

Logs never contain raw ticket bodies, secrets, the gateway hostname or the webhook secret (scrubbed
by `app/core/scrub.py`). Every run's trace is in Postgres (`agent_runs`, `run_spans`, `llm_calls`);
only live and demo runs go to Langfuse.

## Backup and restore (verified)

Use the Python entry point (works the same on Windows and Linux; no shell redirects):

```bash
uv run python -m app.ops.backup create          # data/backups/creddesk-<UTC>.dump + .json manifest
uv run python -m app.ops.backup restore-test    # newest dump -> scratch DB, verify, boot the app
uv run python -m app.ops.backup list
uv run python -m app.ops.backup prune --keep 14 # retention: newest 14 dumps
```

- **Consistent while running.** The manifest's row counts and the dump come from the same
  exported snapshot (`pg_export_snapshot()` + `pg_dump --snapshot`), so api and worker keep
  running during a backup.
- **Verified restore.** `restore-test` checks the SHA-256, restores into `creddesk_restore_test`
  (the only database it ever creates or drops), compares every table's row count with the
  manifest, checks the Alembic revision and pgvector, then builds the app against the restored
  database and calls `/health`. Exit code 0 only if all of that holds.
- **Measured 2026-11-27:** a 10.6 MB dump of 38 tables / 55,286 rows taken while replays were
  writing; restore-test: 0 count differences, alembic 0005, pgvector ok, `/health` 200.
- **Schedule** (assumption: daily, keep 14): Windows Task Scheduler or cron runs
  `uv run python -m app.ops.backup create` then `prune --keep 14`; run `restore-test` weekly.
- **Storage.** `data/backups/` is gitignored. Copy dumps to encrypted storage you control (for
  example an encrypted external disk); they hold synthetic data and redacted ticket text but are
  confidential anyway. Never commit or upload them.
- **Real restore** (after a loss): stop writers, restore and verify, then swap databases:

  ```bash
  docker compose stop api worker
  uv run python -m app.ops.backup restore-test --file data/backups/<dump> --keep-db
  docker compose exec -T postgres psql -U creddesk -d postgres -c "ALTER DATABASE creddesk RENAME TO creddesk_old"
  docker compose exec -T postgres psql -U creddesk -d postgres -c "ALTER DATABASE creddesk_restore_test RENAME TO creddesk"
  docker compose up -d api worker
  uv run python -m app.smoke --base-url http://localhost:8000
  ```

## Migrations and rollback

```bash
docker compose run --rm migrate                                  # upgrade to head
docker compose run --rm migrate alembic current
docker compose run --rm migrate alembic downgrade -1             # roll back one revision
```

- Take a backup before any downgrade: downgrades drop the tables that revision created.
- Roll back the code (image) together with the schema; an older image on a newer schema is not
  supported.
- Migrations 0001–0006 (0006 adds the `unknown` action status); `tests/db` checks that the
  models match the migrations. Take a backup (`app.ops.backup create`) before any up/downgrade.

## Token budgets and the LLM gateway

- `DAILY_TOKEN_BUDGET` caps live traffic; each batch job has its own budget (`BATCH_TOKEN_BUDGET`).
  Usage is the sum of `llm_calls` rows per budget key:

  ```sql
  SELECT budget_key, sum(tokens_in + tokens_out) AS tokens, count(*) AS calls
  FROM llm_calls WHERE at > now() - interval '1 day' GROUP BY 1 ORDER BY 2 DESC;
  ```

- When a budget is exhausted, LLM calls stop, tickets route to humans, and Slack gets one alert.
  The kill switch for auto-replies is `AUTO_REPLY_ENABLED=false` (forces draft mode everywhere);
  restart api and worker after changing `.env`.

## Outage handling

| Outage | What CredDesk does | What you do |
|---|---|---|
| **Gateway down / errors** | Retries with backoff and jitter; after 5 consecutive failures the circuit breaker opens, LLM calls pause, tickets go to humans (escalate/draft), Slack is alerted. | Check `uv run python -m app.integrations.llm.smoke`; tell the gateway owner. The breaker closes on its own after the cool-down. |
| **One model misbehaving** | Output that fails validation is repaired at most twice, then the run fails closed (auto → draft → escalate). | Re-run the capability probe; switch the role in `.env` (`MODEL_TRIAGE`, `MODEL_REASONING`) only after an eval run. |
| **Embeddings down** | Retrieval degrades to keyword-only search and marks the result `degraded`; the relevance gate is stricter. | Nothing urgent; re-index is not needed afterwards. |
| **JSM down** | Webhooks stop arriving; Jira retries deliveries (up to 5 times). JSM API writes retry with backoff, then the job fails and is retried by the queue. | Watch `jobs` for failures; nothing is lost while jobs remain queued. |
| **Postgres down** | `/health` returns 503; the worker can't claim jobs; webhook deliveries fail and Jira retries them. | `docker compose restart postgres`; check disk space; restore from backup if the volume is damaged. |
| **Slack down** | Alerts are logged and deduplicated; the pipeline continues. | None. |
| **Tunnel down** | No webhooks reach CredDesk; Jira retries. | `docker compose --profile tunnel restart tunnel`; check the authtoken and the domain. |

## Worker recovery, retries and dead letters

- Jobs are claimed with `FOR UPDATE SKIP LOCKED`; a crashed worker's job is reaped after the
  visibility timeout and retried.
- Failures retry with exponential backoff and jitter, at most 5 attempts, then the job is `dead`.

```sql
SELECT id, kind, attempts, last_error, updated_at FROM jobs WHERE status = 'dead' ORDER BY updated_at DESC;
-- after fixing the cause, requeue one job:
UPDATE jobs SET status = 'queued', attempts = 0, run_after = now(), last_error = NULL WHERE id = <id>;
```

Every side effect is idempotent (`actions` table, key = ticket key + action + source event id), so
requeueing a job never posts the same comment or alert twice. Check the job's status values in
`app/queue/queue.py` before running the update.

## Running without containers

If Docker images fail to build but Postgres runs:

```bash
docker compose up -d postgres
uv sync && uv run alembic upgrade head
uv run uvicorn app.main:app --port 8000
uv run python -m app.queue.worker
npm --prefix dashboard install && npm --prefix dashboard run build   # served at /dashboard
```

## Disaster recovery notes

- State lives in the `pgdata` volume (app data, KB chunks and vectors, jobs, traces) and `./data`
  (crawled KB sources, generated synthetic data). Both are rebuildable: the KB from approved sources
  (`docs/RAG_OPERATIONS.md`), synthetic data from seeds (`seeds/`, deterministic per `SEED`).
- What isn't rebuildable: live ticket history, feedback and field agreement. Back those up (above).
- JSM stays the system of record for tickets, SLAs and routing; CredDesk can re-sync the changelog
  with `uv run python -m app.analytics.sync`.
- Secrets live only in `.env`; keep a copy in a password manager, never in the repo.
- Recovery target for this local demo: restore the latest dump, `up -d --build`, run the smoke test.

## Monitoring and alerts

Checks (`app/ops/monitor.py`; thresholds are operational assumptions, tunable in code):

| Check | Fails when | Usual cause → action |
|---|---|---|
| `queue_backlog` | ≥ 200 due jobs | burst or slow gateway → watch; add a worker if it keeps growing |
| `queue_oldest_wait_s` | oldest due job waited ≥ 15 min | **worker down** → `docker compose ps`, restart worker |
| `stale_running_jobs` | a job "running" ≥ 15 min | worker crashed mid-job → reaped and retried automatically |
| `dead_jobs_last_hour` | any job dead-lettered | see "Worker recovery" above |
| `unknown_outcome_writes` | any JSM write with an unknown outcome | see "Unknown outcomes" below |
| `llm_error_rate_15m` | ≥ 25% of ≥ 8 gateway calls failed | gateway outage → breaker opens, tickets go to people |
| `auto_reply_spike` | last hour's live auto share > 2× the 7-day share (≥ 10 runs) | possible misbehaviour → `AUTO_REPLY_ENABLED=false`, investigate |
| `database_size_mb` | ≥ 5,000 MB | prune old traces and backups; check disk |

- **In the worker**: `uv run python -m app.ops.monitor --schedule` once; the `ops_monitor` job then
  re-runs every `OPS_MONITOR_INTERVAL_S` (300 s) and posts one Slack alert per failing check per
  hour.
- **From the API** (works while the worker is down): `GET /admin/ops/status` with
  `X-Admin-Key`; point any uptime checker at it and at `GET /health`.
- **Ad hoc**: `uv run python -m app.ops.monitor --once` (exit 1 if any check fails).
- Other alerts already wired: LLM and embeddings circuit breakers opening, token budgets exhausted,
  SLA breach risk (SLA monitor), and escalations that carry a Slack flag.
- **Not covered**: host CPU, memory and disk alerts. Docker healthchecks restart unhealthy
  containers; host-level monitoring is the operator's job in this local deployment.

Useful SQL:

```sql
SELECT status, count(*) FROM jobs GROUP BY 1;                                  -- queue states
SELECT kind, status, count(*) FROM actions GROUP BY 1, 2;                      -- side effects
SELECT role, status, count(*), round(avg(latency_ms)) FROM llm_calls
  WHERE at > now() - interval '1 hour' GROUP BY 1, 2;                          -- gateway health
SELECT mode, count(*) FROM agent_runs WHERE source = 'live'
  AND started_at > now() - interval '1 day' GROUP BY 1;                        -- auto/draft/escalate
```

## Unknown outcomes (uncertain JSM writes)

A JSM write that timed out, lost its connection or got a 5xx after it was sent may or may not
have happened. CredDesk records it as `unknown` (never `done`, never blindly retried):

- On the job's next attempt, comments are **reconciled** first (CredDesk looks for its own comment
  with the same body), transitions by reading the issue status; field and label PUTs are simply
  repeated (idempotent). Found → `done`; certainly absent → posted once.
- Without a reconcile function (e.g. widget ticket creation), the action stays `unknown`, the job
  fails, and `unknown_outcome_writes` alerts. A person checks JSM, then marks it:

  ```sql
  SELECT idempotency_key, ticket_key, kind, at FROM actions WHERE status = 'unknown';
  -- it did happen:      UPDATE actions SET status = 'done'   WHERE idempotency_key = '<key>';
  -- it did not happen:  UPDATE actions SET status = 'failed' WHERE idempotency_key = '<key>';
  ```

States: jobs `queued` → `running` → `done`, or retried with backoff, or `dead` after 5 attempts;
actions `pending` → `done` | `failed` (definitely not applied; retryable) | `unknown` (reconcile
first).

## Credential rotation

| Secret | Rotate | How |
|---|---|---|
| `BIFROST_API_KEY` | on exposure, or per the gateway owner | new key from the owner → `.env` → `docker compose up -d api worker` → `uv run python -m app.integrations.llm.smoke` |
| `JSM_API_TOKEN` | ≤ 365 days (service-account tokens expire in 1–365 days) | create a new token **as CredDesk** → `.env` → restart → revoke the old one; `JSM_BOT_ACCOUNT_ID` stays the same |
| `JSM_WEBHOOK_SECRET` | on exposure | update the JSM system webhook and `.env` together; deliveries signed with the old secret get 401 and Jira retries them |
| `ADMIN_API_KEY` | on exposure or staff change | new value in `.env`, restart api, sign in to the dashboard again |
| `SLACK_WEBHOOK_URL`, `LANGFUSE_*`, `NGROK_AUTHTOKEN` | on exposure | regenerate in the provider's console → `.env` → restart |

Secrets live only in `.env` (gitignored) and a password manager; logs and traces scrub them.

## Incident response

1. **Contain.** Wrong or unsafe replies: set `AUTO_REPLY_ENABLED=false` and restart api and worker
   (everything becomes drafts for people). Suspected abuse through webhooks: stop the tunnel
   (`docker compose --profile tunnel stop tunnel`). Bad JSM writes: clear `JSM_BOT_ACCOUNT_ID` and
   restart (all writes refused, reads continue).
2. **Assess.** `GET /admin/ops/status`; `agent_runs`, `run_spans` and `llm_calls` for the
   affected `ticket_key`/`trace_id` (traces are redacted); the JSM changelog shows exactly what
   CredDesk's account changed.
3. **Recover.** Fix forward or roll back the image (below); requeue dead jobs; reconcile
   `unknown` actions; restore from backup only for data loss.
4. **Learn.** Add the case to the adversarial or dev set, record the decision in
   `docs/DECISIONS.md`, and run the fast suite before turning auto replies back on.

## Deployment and rollback

Step-by-step deploy, update and rollback (with the public HTTPS checks) are in
[DEPLOYMENT.md](DEPLOYMENT.md). Short version:

- Deploy: `git pull` → `uv sync` → `uv run python -m app.ops.backup create` →
  `docker compose --profile tunnel up -d --build` (the `migrate` service upgrades the schema
  first) → `uv run python -m app.smoke --base-url http://localhost:8000 --public`.
- Rollback: backup, check out the previous commit, `docker compose run --rm migrate alembic
  downgrade <revision>` if its schema is older, rebuild, smoke test. Code and schema roll back
  together.
- Staging: a second checkout with its own `COMPOSE_PROJECT_NAME`, database volume, sandbox JSM
  project and ports. No cloud deployment (ADR-001, rule 19).

## Load testing

`uv run python -m app.ops.loadtest` starts an isolated API (port 8001, scratch database
`creddesk_loadtest`, no worker, no JSM or Slack) and drives signed webhooks at 10, 25 and 50
concurrent clients, a 300-request burst and 60 s at 50 req/s, mixing duplicates and bad
signatures, then checks the database (exactly one event per unique delivery).

Measured 2026-11-27 on this Windows host (8 CPUs), one uvicorn process:

| Scenario | Throughput | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|
| 10 concurrent × 1,000 | 84 req/s | 98 ms | 175 ms | 256 ms | 0 |
| 25 concurrent × 1,000 | 59 req/s | 384 ms | 797 ms | 988 ms | 0 |
| 50 concurrent × 1,000 | 66 req/s | 593 ms | 2.18 s | 3.44 s | 0 |
| burst of 300 | 102 req/s | 2.35 s | 2.83 s | 2.83 s | 0 |
| 50 req/s for 60 s | 50 req/s | 34 ms | 470 ms | 1.0 s | 0 |

Re-run on the go-live build (2026-11-27, same host, eval batch jobs running at the same time):

| Scenario | Throughput | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|
| 10 concurrent × 1,000 | 78 req/s | 103 ms | 191 ms | 333 ms | 0 |
| 25 concurrent × 1,000 | 96 req/s | 257 ms | 396 ms | 477 ms | 0 |
| 50 concurrent × 1,000 | 76 req/s | 527 ms | 1.60 s | 2.55 s | 0 |
| burst of 300 | 92 req/s | 2.91 s | 3.16 s | 3.17 s | 0 |
| 50 req/s for 60 s | 50 req/s | 25 ms | 219 ms | 828 ms | 0 |

5,546 unique deliveries stored exactly once; the 200-request burst got 60 × 202 and 140 × 429.
On Windows the load generator itself can hit WinError 10055 (socket buffers) on a busy host;
rerun, it is client-side.

Every scenario stored exactly one event per unique delivery (dedupe exact), none for bad
signatures; the production limiter answered the excess of a 200-request burst with 429s, never
5xx. Postgres stayed under 8% CPU. Latency at 50 concurrent comes from one API process: run more
uvicorn workers if Jira ever delivers that fast. Ticket *processing* is bounded by the shared
gateway (about 4–5 tickets per minute at concurrency 2 in replay), not by intake; the widget
streams progress events and never waits for JSM writes.
