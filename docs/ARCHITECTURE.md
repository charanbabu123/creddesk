# CredDesk architecture

This document grows phase by phase. It describes only what is built; planned parts are marked
*(planned, Phase N)*.

## Knowledge pipeline and RAG (Phase 2, built)

```mermaid
flowchart TD
    S[config/kb_sources.yaml<br/>approved sources] --> G[Source governance<br/>app/kb/sources.py]
    G --> C[Crawler: sitemap + RFC 9309 robots,<br/>1 req/s, allowlist, SSRF guards<br/>app/kb/crawler.py]
    G --> M[Markdown sources<br/>kb_internal/, kb_authored/]
    C --> N[Normalizer: article body → Markdown,<br/>steps/tables/warnings kept<br/>app/kb/normalize.py]
    M --> N
    N --> Q{Quality + injection + PII checks}
    Q -->|quarantined / failed| D[(kb_documents)]
    Q -->|active| D
    D --> K[Heading-aware chunker<br/>350 tok, 15% overlap<br/>app/kb/chunker.py]
    K --> E[Gateway embedder<br/>qwen3-embedding 0.6B, 1024d<br/>cache + budgets]
    E --> I[(kb_chunks: vector + tsvector<br/>HNSW + GIN, per generation)]

    U[Question] --> P[Query prep: redact PII,<br/>identifiers, live-data + injection flags<br/>app/kb/query.py]
    P --> V[Vector top 50<br/>filters in SQL]
    P --> W[Keyword FTS top 50<br/>filters in SQL]
    I --> V
    I --> W
    V --> F[RRF k=60<br/>app/kb/fusion.py]
    W --> F
    F --> R[Optional reranker<br/>off by default]
    R --> GT{Relevance gate<br/>app/kb/gate.py}
    GT -->|abstain / clarify / tools /<br/>refuse / escalate / conflict| X[Safe deterministic reply]
    GT -->|answer| CX[Context assembler<br/>delimited, budgeted<br/>app/kb/context.py]
    CX --> L[LLM: rag.answer prompt,<br/>Pydantic output, no tools]
    L --> CV{Citation + grounding checks<br/>app/guardrails/grounding.py}
    CV -->|fail ×2| X
    CV -->|pass| A[Answer with citations]
```

**One shared service.** `RagService.answer` (`app/kb/answer.py`) is the single path. The widget
(Phase 5), the agent's compose step (Phase 4), MCP's knowledge tool (Phase 4), evals and replay
all call it.

**Trust boundaries**
- Access control is decided server-side, from the authenticated role (`AccessContext`). It is
  applied in SQL to both search arms and to the detail fetch. The question text can't widen it.
- Retrieved text is data. It is wrapped in `<kb_document>` elements, any wrapper text inside the
  content is neutralized, and no tools are offered to the model during RAG.
- Every answer sentence must cite the assembled context. Numbers and URLs must come from the
  cited sources, and promises are rejected, all deterministically.
- Live, account-specific questions are never answered from the KB. The gate routes them to tools,
  which require identity verification *(Phase 4)*.

**Data stores (Postgres 16 + pgvector)**
- `kb_sources`, `kb_documents`, `kb_index_generations`, `kb_chunks`
- `kb_embedding_cache`, `kb_index_runs`, `kb_query_log`
- embedding usage in `llm_calls`

Raw and normalized files live under `data/kb/` (gitignored).

**Failure modes**
- The embedding endpoint is down → keyword-only results, flagged `degraded`.
- The active generation doesn't match the configured model → vector search disabled.
- The chat model fails → `error` status, which callers treat as "hand to a person".

## End-to-end flow (all built; see docs/PROJECT_WALKTHROUGH.md for the narrative)

| step | component | status (2026-11-27) |
|---|---|---|
| Widget question or JSM ticket | `app/assist/`, `POST /webhooks/jsm` | built; widget verified live (smoke), webhook intake load-tested |
| Redaction + injection screen | `app/guardrails/redaction.py`, `injection.py`, `injection_llm.py` | built; red-team 0/48 success with LLM triage |
| Triage + priority rules | `app/agent/nodes/triage.py` (`triage.classify@2`), `priority.py` | built; fast suite measured |
| Identity verification + tools | `app/tools/` | built; 0 verification leaks |
| KB answer with citations | `app/kb/answer.py` (`rag.answer@2`), `app/guardrails/grounding.py` | built; dev answer eval measured |
| Mode decision + JSM writes + Slack | `app/agent/policies.py`, `act.py`, `jsm/writer.py` | built; live JSM writes blocked until CredDesk's own account exists (enforced by `check_write_identity`) |
| Uncertain writes | `app/queue/actions.py` (`unknown` + reconcile) | built (migration 0006) |
| Analytics, intelligence, dashboard | `app/analytics/`, `app/intel/`, `dashboard/` | built; support analytics on simulated histories |
| Operations | `app/ops/` (backup, monitor, loadtest) | built; restore and load test measured |
