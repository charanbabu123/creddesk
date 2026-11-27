"""Agent entry points (contract C8): `build_agent_deps`, `run_ticket`, `draft_for_ticket`.

`run_ticket` upserts the ticket row (redacted text only), runs the graph inside one traced run
(Postgres always; Langfuse only for live and demo runs) and returns an `AgentResult`.
`draft_for_ticket` re-runs the graph on a stored ticket with no side effects (MCP draft_reply).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.agent.deps import AgentDeps, TriagePreference
from app.agent.graph import GRAPH_VERSION, RunCtx, build_graph
from app.agent.keyword_triage import default_keyword_triage
from app.agent.state import AgentResult, AgentState, Channel, TicketInput
from app.core.alerts import Alerter
from app.core.settings import Settings
from app.db.models import KB_EMBEDDING_DIM, Ticket
from app.guardrails.redaction import redact
from app.integrations.jsm.base import FakeJSMClient, JSMClient
from app.integrations.jsm.writer import JSMWriter
from app.integrations.llm.budget import BudgetScope
from app.tools.context import ToolContext
from app.tracing.base import RunSource, Tracer, default_mask

log = logging.getLogger(__name__)

_TICKET_SOURCE = {"widget": "widget", "email": "email", "replay": "replay"}


def pii_mask(value: Any) -> Any:
    """Span masking hook (SPEC §22): redact SSN/DOB/patient details, then scrub gateway host and
    secrets. Applied before spans reach Postgres or Langfuse."""
    if isinstance(value, str):
        return default_mask(redact(value).text)
    if isinstance(value, dict):
        return {k: pii_mask(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [pii_mask(v) for v in value]
    return default_mask(value)


def build_tracer_for(settings: Settings, engine: Engine) -> Tracer:
    """The shared tracer (Postgres always; Langfuse for live/demo runs only) with the PII mask."""
    from app.tracing.factory import build_tracer

    tracer = build_tracer(settings, engine)
    tracer.mask = pii_mask
    return tracer


def build_jsm(settings: Settings) -> JSMClient:
    if settings.jsm_base_url and settings.jsm_email and settings.jsm_api_token.get_secret_value():
        from app.integrations.jsm.client import build_jsm_client

        return build_jsm_client(settings)
    return FakeJSMClient()


def build_agent_deps(
    settings: Settings,
    *,
    source: RunSource = "live",
    engine: Engine | None = None,
    jsm: JSMClient | None = None,
    triage: TriagePreference = "llm",
    use_llm: bool = True,
    act: bool = True,
    batch_budget: BudgetScope | None = None,
) -> AgentDeps:
    """Wire the agent. Live traffic is charged to the daily budget; a batch job (replay, evals)
    passes its own `batch_budget` so it can never eat the live budget (CLAUDE.md rule 16)."""
    from app.db.session import get_engine
    from app.integrations.embeddings.factory import build_embedder
    from app.integrations.llm.factory import build_llm_stack
    from app.integrations.slack.client import build_slack_client
    from app.kb.answer import RagService
    from app.kb.health import check_kb_health
    from app.kb.retriever import Retriever

    engine = engine or get_engine(settings.database_url)
    tracer = build_tracer_for(settings, engine)
    llm = None
    if use_llm and settings.bifrost_base_url:
        from app.cache.exact import ExactCache

        llm = build_llm_stack(settings, tracer=tracer).client
        llm.cache = ExactCache(engine)  # temperature-0 roles only (SPEC 15)
    health = check_kb_health(engine, settings)
    embedder = None
    if health.vector_enabled:
        try:
            embedder = build_embedder(settings, scope=batch_budget)
            if embedder.dim != KB_EMBEDDING_DIM:
                # e.g. a local fastembed model against the 1024-dim gateway index: never mix.
                log.warning("embedder dimension differs from the KB index; keyword-only retrieval")
                embedder = None
        except Exception:
            log.warning("embedder unavailable; keyword-only retrieval")
    retriever = Retriever(engine, embedder, vector_enabled=embedder is not None)
    jsm = jsm or (build_jsm(settings) if act else FakeJSMClient())
    alerter = Alerter(build_slack_client(settings.slack_webhook_url.get_secret_value()), engine)
    daily = settings.daily_token_budget

    def budget() -> BudgetScope:
        return batch_budget if batch_budget is not None else BudgetScope.live(daily)

    semantic = None
    if embedder is not None:
        from app.cache.semantic import SemanticAnswerCache

        semantic = SemanticAnswerCache(engine, embedder)
    extra: dict[str, object] = {}
    if llm is not None:
        from app.guardrails.injection_llm import screen

        classifier_llm = llm

        def injection_classifier(text: str) -> bool:
            # Heuristics OR the LLM classifier; a classifier error fails closed (suspected).
            return screen(text, classifier_llm, budget()).suspected

        extra["injection_classifier"] = injection_classifier
    return AgentDeps(
        settings=settings,
        engine=engine,
        tracer=tracer,
        keyword=default_keyword_triage(),
        budget=budget,
        source=source,
        llm=llm,
        retriever=retriever,
        rag=RagService(retriever, llm, semantic_cache=semantic) if llm is not None else None,
        jsm=jsm,
        writer=JSMWriter(engine, jsm) if act else None,
        alerter=alerter if act else None,
        triage_preference=triage,
        act_enabled=act,
        persist=act,
        extra=extra,
    )


def upsert_ticket(engine: Engine, ticket: TicketInput, split: str | None = None) -> None:
    """Store the ticket with redacted text only (CLAUDE.md rule 3)."""
    subject, body = redact(ticket.subject), redact(ticket.body)
    values = {
        "key": ticket.key,
        "source": _TICKET_SOURCE.get(ticket.channel, "jsm"),
        "requester_email": ticket.requester_email,
        "subject_redacted": subject.text,
        "body_redacted": body.text,
        "pii_kinds": sorted({*subject.kinds, *body.kinds}),
        "phi": subject.phi or body.phi,
        "split": split,
        "updated_at": datetime.now(UTC),
    }
    stmt = pg_insert(Ticket).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[Ticket.key],
        set_={k: stmt.excluded[k] for k in values if k not in ("key", "source")},
    )
    with engine.begin() as conn:
        conn.execute(stmt)


def run_ticket(deps: AgentDeps, ticket: TicketInput) -> AgentResult:
    result: AgentResult | None = None
    for kind, value in stream_ticket(deps, ticket):
        if kind == "result" and isinstance(value, AgentResult):
            result = value
    if result is None:  # pragma: no cover - stream_ticket always ends with a result or raises
        raise RuntimeError("agent produced no result")
    return result


def stream_ticket(deps: AgentDeps, ticket: TicketInput) -> Iterator[tuple[str, object]]:
    """Runs the graph, yielding ("node", <name>) as each node finishes, then ("result", result).
    The widget maps node names to progress events; no model text is ever streamed."""
    started = time.perf_counter()
    if deps.persist and not ticket.is_followup:  # a follow-up keeps the original text
        upsert_ticket(deps.engine, ticket)
    run = deps.tracer.start_run(deps.source, ticket_key=ticket.key, graph_version=GRAPH_VERSION)
    tools = ToolContext(
        engine=deps.engine,
        requester_email=ticket.requester_email,
        channel=ticket.channel,
        retriever=deps.retriever,
        session_authenticated=ticket.session_authenticated,
        max_calls=deps.max_tool_calls,
        tracer=deps.tracer,
        run=run,
    )
    rc = RunCtx(run=run, tools=tools)
    final: dict[str, Any] | None = None
    try:
        graph = build_graph(deps, rc)
        for mode, chunk in graph.stream(
            AgentState(ticket=ticket), stream_mode=["updates", "values"]
        ):
            if mode == "updates" and isinstance(chunk, dict):
                for name in chunk:
                    yield "node", name
            elif mode == "values" and isinstance(chunk, dict):
                final = chunk
        state = AgentState.model_validate(final)
    except Exception as exc:
        deps.tracer.finish_run(run, mode="escalate", outcome=f"error:{type(exc).__name__}")
        raise
    deps.tracer.finish_run(run, mode=state.mode, outcome="ok")
    yield "result", to_result(state, run.id, int((time.perf_counter() - started) * 1000), None)


def to_result(state: AgentState, run_id: Any, latency_ms: int, error: str | None) -> AgentResult:
    return AgentResult(
        key=state.ticket.key,
        run_id=run_id,
        mode=state.mode or "escalate",
        mode_reasons=state.mode_reasons,
        reply_text=state.reply_text,
        citations=state.citations,
        reply_confidence=state.reply_confidence,
        triage=state.triage,
        priority=state.priority,
        verification=state.verification,
        tools_called=state.tools_called,
        labels=state.labels,
        guardrails=state.guardrails,
        actions=state.actions,
        tokens_in=state.tokens_in,
        tokens_out=state.tokens_out,
        latency_ms=latency_ms,
        error=error,
    )


def draft_for_ticket(deps: AgentDeps, ticket_key: str) -> AgentResult:
    """Re-run the agent on a stored (redacted) ticket and return the reply; never posts anything."""
    with deps.engine.connect() as conn:
        row = conn.execute(
            select(
                Ticket.key,
                Ticket.requester_email,
                Ticket.subject_redacted,
                Ticket.body_redacted,
                Ticket.source,
            ).where(Ticket.key == ticket_key)
        ).first()
    if row is None:
        raise LookupError(f"unknown ticket {ticket_key}")
    channel: Channel = "widget" if row.source == "widget" else "portal"
    ticket = TicketInput(
        key=row.key,
        requester_email=row.requester_email,
        subject=row.subject_redacted,
        body=row.body_redacted,
        channel=channel,
        source_event_id="mcp-draft",
    )
    quiet = AgentDeps(**{**deps.__dict__, "act_enabled": False, "persist": False, "writer": None})
    return run_ticket(quiet, ticket)
