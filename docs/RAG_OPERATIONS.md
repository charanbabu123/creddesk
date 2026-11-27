# RAG operations runbook

How to run, inspect and change the knowledge base. All commands work on Windows and Linux. Each
command loads `.env`; `EMBEDDINGS_PROVIDER=bifrost` must be set there.

## Where everything lives

| What | Where | How to look at it |
|---|---|---|
| Approved sources | `config/kb_sources.yaml` → table `kb_sources` | `psql … -c "select id, approval_status, active, last_success_at from kb_sources"` |
| Raw crawled HTML | `data/kb/raw/<source>/<sha256>.html` (gitignored) | open the file |
| Normalized text | table `kb_documents.normalized_md`; copy in `data/kb/normalized/<source>/` | open the `.md` file |
| Document lifecycle | `kb_documents.status` (+ `status_reason`, `version`, `quality`) | `select status, count(*) from kb_documents group by 1` |
| Chunks and vectors | `kb_chunks` (vector(1024), tsvector, HNSW and GIN indexes) | `select heading_path, tokens from kb_chunks where generation_id = …` |
| Index generations | `kb_index_generations` (one active per purpose) | `select name, purpose, status, kb_version from kb_index_generations` |
| Embedding cache | `kb_embedding_cache` | row count = embedded texts |
| Index runs | `kb_index_runs` (mode, counts, status) | latest rows |
| Retrieval log (redacted) | `kb_query_log` | `select at, source, role, gate_outcome, query_redacted from kb_query_log order by at desc limit 20` |
| Embedding/LLM usage ledger | `llm_calls` (role `embedding`) | `select role, sum(tokens_in) from llm_calls group by 1` |
| Crawl reports | `data/kb/reports/crawl-*.json` | open the file |
| Eval reports | `evals/reports/retrieval-*.md/json` | open the `.md` |
| Verified embedding config | `config/embeddings.yaml` | open the file |

`psql` shortcut: `docker compose exec postgres psql -U creddesk -d creddesk`.

## Everyday commands

```
uv run python -m app.integrations.embeddings.probe        # verify model + dimension (2 tiny calls)
uv run python -m app.kb.crawl --sync-only                 # copy config/kb_sources.yaml into the DB
uv run python -m app.kb.crawl --source kb_authored        # ingest one source (no embeddings)
uv run python -m app.kb.crawl --source public_kb --dry-run
uv run python -m app.kb.index --dry-run                   # plan + token estimate, no writes
uv run python -m app.kb.index                             # incremental: only changed docs embed
uv run python -m app.kb.search "what does UPL-102 mean" --role practitioner --explain
uv run python -m app.kb.gaps                              # KB-gap report
uv run python -m evals.retrieval --split dev --modes vector,keyword,hybrid
```

API, which needs a strong `ADMIN_API_KEY`: `GET /reports/kb-gaps` and `POST /admin/kb/search`
(`{"query": "...", "role": "practitioner"}`), each with the header `X-Admin-Key`.

## Approving, updating and removing sources

1. **Add or approve:** add the source to `config/kb_sources.yaml` with `approval_status: approved`
   and `active: true`, and give the owner and audience. Bump its `version`, and have the change
   reviewed in git. Then run `crawl --sync-only`, `crawl --source <id>` and `index`.
2. **Update content:** re-run `crawl --source <id>`, then `index`. Unchanged documents keep their
   version and embed nothing; changed ones are re-chunked and re-embedded in one transaction each.
3. **Remove a page:** a complete crawl marks pages missing from the sitemap as `removed`. For
   Markdown sources, deleting the file does the same. The next `index` deactivates their chunks.
   A limited crawl (`--limit`) never removes anything.
4. **Retire a source:** set `approval_status: retired` and `active: false`, then `--sync-only`. Its
   chunks stop being served immediately, because the SQL filter checks the source, even before
   re-indexing.
5. **Quarantine:** documents with injection signals or PII-shaped text are stored as `quarantined`
   and never indexed. Review the text, fix or reject the source document, then re-crawl.

## Re-indexing and changing the embedding model

- **Full rebuild (same model):** `index --full` builds a shadow generation. Evaluate it with
  `evals.retrieval --generation <name>`, then `index --activate-name <name>`. The swap is one
  transaction. The embedding cache makes this nearly free when only chunking changed.
- **New embedding model, same dimension:**
  1. Change `EMBEDDING_MODEL`.
  2. Run the probe with `--accept-new-revision`.
  3. Run `index --full`, evaluate the new generation on dev, then activate it.
  The startup check refuses vector search while the active generation and the configured model
  disagree; retrieval falls back to keyword-only, flagged as degraded.
- **New dimension:** needs a migration with a new `vector(n)` column and HNSW index (HNSW supports
  up to 2,000 dims). Run the probe, then build and activate a new generation. Never re-dimension
  the existing column in place.
- **Model changed silently:** if the probe says the canary no longer matches, the vectors in the
  index came from a different model. Rebuild before trusting retrieval.

## Troubleshooting

| Symptom | Check |
|---|---|
| `refused: embedder returns 384 dims` | `.env` still says `EMBEDDINGS_PROVIDER=fastembed`; set `bifrost` |
| Search says `degraded=vector_disabled` | `uv run python -m app.kb.search ... ` prints the health problems (generation/config mismatch, missing `config/embeddings.yaml`) |
| `degraded=embedding_failed:CircuitOpen` | gateway embedding endpoint down; keyword-only results continue; re-run the probe |
| Crawl shows `robots_disallowed` for everything | robots.txt was unreachable (5xx): RFC 9309 says to treat that as "disallow all"; retry later |
| A page is `failed: no_content` | the site layout changed; update `content_selector` in `config/kb_sources.yaml` |
| Answers keep abstaining | `app.kb.gaps`: look for uncovered topics and unanswered queries; check `gate.min_similarity` against the latest dev sweep |
