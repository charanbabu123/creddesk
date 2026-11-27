"""Typed inputs, state and results for the resolution agent (SPEC §12)."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Mode = Literal["auto", "draft", "escalate"]
Channel = Literal["widget", "portal", "email", "api", "replay"]
TriageSource = Literal["llm", "keyword_fallback"]


class TicketInput(BaseModel):
    """One ticket as the agent sees it. `subject`/`body` are raw here and redacted in preprocess;
    they are never logged or stored unredacted."""

    model_config = ConfigDict(extra="forbid")

    key: str
    requester_email: str | None
    subject: str = ""
    body: str = ""
    channel: Channel = "portal"
    source_event_id: str = "initial"
    # Follow-up context
    is_followup: bool = False
    prior_auto_replies: int = 0
    # Widget: the session's demo login (strong identity)
    session_authenticated: bool = False


class TriageResult(BaseModel):
    intent: str
    secondary_intents: list[str] = Field(default_factory=list)
    product_area: str
    persona: str
    component: str
    request_type: str
    sentiment: str
    priority_facts: dict[str, Any]
    referenced_ids: dict[str, str | None] = Field(default_factory=dict)
    summary: str = ""
    confidence: dict[str, float] = Field(default_factory=dict)
    injection_suspected: bool = False
    language: str = "en"
    source: TriageSource = "llm"


class PriorityOut(BaseModel):
    computed: str
    # None = withheld: on injection-suspected tickets, text-derived priority facts are untrusted,
    # so CredDesk writes no priority and a person in the Escalations queue sets it.
    applied: str | None
    rule: str
    p0_suggested: bool


class VerificationOut(BaseModel):
    status: str
    practitioner_id: int | None = None
    strength: str | None = None
    via: str | None = None


class ToolCallOut(BaseModel):
    name: str
    args: dict[str, Any]
    ok: bool
    error: str | None = None
    result: dict[str, Any] | None = None


class CitationOut(BaseModel):
    kind: Literal["kb", "data"]
    ref: str
    title: str | None = None
    url: str | None = None
    section: str | None = None


class GuardrailsOut(BaseModel):
    injection_suspected: bool = False
    injection_signals: list[str] = Field(default_factory=list)
    pii_kinds: list[str] = Field(default_factory=list)
    phi: bool = False
    policy_violations: list[str] = Field(default_factory=list)
    grounding_ok: bool | None = None


class AgentState(BaseModel):
    """LangGraph state. Every node returns a partial update of these fields."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    ticket: TicketInput
    subject_redacted: str = ""
    body_redacted: str = ""
    guardrails: GuardrailsOut = Field(default_factory=GuardrailsOut)
    language: str = "en"
    customer_tier: str = "provider_self_serve"
    triage: TriageResult | None = None
    triage_error: str | None = None
    priority: PriorityOut | None = None
    verification: VerificationOut | None = None
    plan: list[dict[str, Any]] = Field(default_factory=list)
    tools_called: list[ToolCallOut] = Field(default_factory=list)
    reply_text: str = ""
    reply_kind: Literal["answer", "safe_reply", "escalation_summary", "none"] = "none"
    citations: list[CitationOut] = Field(default_factory=list)
    reply_confidence: float | None = None
    rag_status: str | None = None
    mode: Mode | None = None
    mode_reasons: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    slack_alert: str | None = None
    errors: list[str] = Field(default_factory=list)
    actions: list[str] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    gather_deadline_hit: bool = False


class AgentResult(BaseModel):
    key: str
    run_id: uuid.UUID | None
    mode: Mode
    mode_reasons: list[str]
    reply_text: str
    citations: list[CitationOut]
    reply_confidence: float | None
    triage: TriageResult | None
    priority: PriorityOut | None
    verification: VerificationOut | None
    tools_called: list[ToolCallOut]
    labels: list[str]
    guardrails: GuardrailsOut
    actions: list[str]
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    error: str | None = None
