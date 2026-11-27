"""Injected dependencies for the agent graph. Nodes never build clients themselves, so tests swap
in fakes and replay runs with JSM faked and no side effects."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import Engine

from app.agent.keyword_triage import KeywordTriage
from app.core.alerts import Alerter
from app.core.settings import Settings
from app.integrations.jsm.base import JSMClient
from app.integrations.jsm.writer import JSMWriter
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import LLMClient
from app.kb.answer import RagService
from app.kb.retriever import Retriever
from app.tracing.base import RunSource, Tracer

TriagePreference = Literal["llm", "keyword"]


@dataclass
class AgentDeps:
    settings: Settings
    engine: Engine
    tracer: Tracer
    keyword: KeywordTriage
    budget: Callable[[], BudgetScope]
    source: RunSource = "live"
    llm: LLMClient | None = None
    retriever: Retriever | None = None
    rag: RagService | None = None
    jsm: JSMClient | None = None
    writer: JSMWriter | None = None
    alerter: Alerter | None = None
    triage_preference: TriagePreference = "llm"
    # Replay and draft_for_ticket compute the plan of side effects without performing them.
    act_enabled: bool = True
    persist: bool = True
    gather_timeout_s: float = 60.0
    max_tool_calls: int = 6
    extra: dict[str, object] = field(default_factory=dict)
