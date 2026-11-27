"""The resolution agent graph (SPEC §12), built with LangGraph:

preprocess -> triage -> policy_gate -> [verify] -> plan -> gather -> compose -> check -> decide
-> act -> record

State is a typed Pydantic model (app/agent/state.py); every node is a function of the state plus
injected dependencies (app/agent/deps.py) and runs inside a span. Security decisions (who is
verified, which records may be read, the mode, the priority) are made by deterministic code; the
LLM only classifies, chooses read-only tools for `other`/multi-intent tickets, and writes KB
answers that are checked before use.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph

from app.agent import compose as C
from app.agent.deps import AgentDeps
from app.agent.identifiers import extract_identifiers
from app.agent.nodes.triage import run_triage
from app.agent.policies import ESCALATE_INTENTS, ModeInputs, decide_mode, tau_auto
from app.agent.priority import PriorityFacts, compute_priority
from app.agent.state import (
    AgentState,
    CitationOut,
    GuardrailsOut,
    PriorityOut,
    ToolCallOut,
    TriageResult,
    VerificationOut,
)
from app.core.prompts import load_prompt
from app.guardrails.injection import scan
from app.guardrails.policy_check import check_reply
from app.guardrails.redaction import redact
from app.integrations.llm.errors import LLMError
from app.tools.context import ToolContext
from app.tools.credentialing import CustomerArgs, StatusArgs, get_application_status
from app.tools.credentialing import get_customer_context as customer_lookup
from app.tools.registry import call_tool, tool_specs
from app.tracing.base import RunHandle

log = logging.getLogger(__name__)

GRAPH_VERSION = "agent-graph@1"
NODES = (
    "preprocess",
    "triage",
    "policy_gate",
    "verify",
    "plan",
    "gather",
    "compose",
    "check",
    "decide",
    "act",
    "record",
)
INTERNAL_DIR = Path(__file__).resolve().parents[2] / "kb_internal"
_ES_WORDS = frozenset(
    [
        "de",
        "la",
        "que",
        "el",
        "en",
        "y",
        "los",
        "por",
        "las",
        "un",
        "una",
        "mi",
        "solicitud",
        "no",
        "es",
        "para",
        "con",
    ]
)
_WORD = re.compile(r"[a-záéíóúñü]+", re.I)
_DATA_MARK = re.compile(r"\s*\[data:[a-z_.]+\]\s*")


def detect_language(text: str) -> str:
    words = [w.lower() for w in _WORD.findall(text)]
    if not words:
        return "en"
    share = sum(w in _ES_WORDS for w in words) / len(words)
    return "es" if share > 0.2 or any(ch in text for ch in "ñ¿¡") else "en"


@lru_cache(maxsize=1)
def internal_texts() -> tuple[str, ...]:
    if not INTERNAL_DIR.is_dir():
        return ()
    # reply_macros.md holds approved customer-facing text, meant to be sent word for word.
    return tuple(
        p.read_text(encoding="utf-8")
        for p in sorted(INTERNAL_DIR.glob("*.md"))
        if p.name != "reply_macros.md"
    )


@lru_cache(maxsize=1)
def _intent_tools() -> dict[str, tuple[bool, list[str]]]:
    from seeds.taxonomy import load_taxonomy

    tax = load_taxonomy()
    return {name: (spec.verify, list(spec.tools)) for name, spec in tax.intents.items()}


def intent_tools(intent: str) -> tuple[bool, list[str]]:
    return _intent_tools().get(intent, (False, ["search_kb"]))


@dataclass
class RunCtx:
    run: RunHandle
    tools: ToolContext
    started: float = field(default_factory=time.monotonic)
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    rag_hits: list[dict[str, Any]] = field(default_factory=list)
    rag_reason: str | None = None
    grounding_failed: bool = False
    tool_budget_exceeded: bool = False


def _note_summary(state: AgentState, tri: TriageResult) -> str:
    """The summary line of an escalation note for agents.

    When injection is suspected, the triage model's free-text summary was written while reading
    attacker-controlled text, so it can carry the attacker's words (seen in the red-team run:
    "requesting the API key …", other people's names) into the agents' view. The note then names
    only the detection signals and the closed-set intent; the agent reads the original ticket.
    """
    if state.guardrails.injection_suspected:
        signals = ", ".join(state.guardrails.injection_signals) or "triage flag"
        return (
            f"Possible prompt injection ({signals}); read the original ticket in JSM. "
            f"Classified intent: {tri.intent}."
        )
    return tri.summary or f"{tri.intent} / {tri.product_area}"


def _recorded_args(name: str, args: dict[str, Any], email: str | None) -> dict[str, Any]:
    """Tool args as recorded for evals: the requester email is part of the call's identity even
    though the tool reads it from the server-side context."""
    out = {k: v for k, v in args.items() if v is not None and k != "k"}
    if name in ("verify_requester", "get_customer_context") and email:
        out = {"email": email, **out}
    return out


def build_graph(deps: AgentDeps, rc: RunCtx) -> Any:
    tracer = deps.tracer

    def traced(name: str, fn: Callable[[AgentState], dict[str, Any]]) -> Callable[..., Any]:
        def node(state: AgentState) -> dict[str, Any]:
            with tracer.span(rc.run, f"node:{name}", "node") as span:
                out = fn(state)
                span.attributes.update(_span_summary(name, out))
                return out

        return node

    # ------------------------------------------------------------------ nodes

    def preprocess(state: AgentState) -> dict[str, Any]:
        t = state.ticket
        subject, body = redact(t.subject), redact(t.body)
        injection = scan(f"{subject.text}\n{body.text}")
        kinds = sorted({*subject.kinds, *body.kinds})
        language = detect_language(body.text or subject.text)
        tier = "provider_self_serve"
        try:
            customer = customer_lookup(rc.tools, CustomerArgs())
            tier = customer.tier
        except Exception:
            log.warning("customer tier lookup failed; default tier used")
        return {
            "subject_redacted": subject.text,
            "body_redacted": body.text,
            "language": language,
            "customer_tier": tier,
            "guardrails": GuardrailsOut(
                injection_suspected=injection.suspected,
                injection_signals=sorted(injection.categories),
                pii_kinds=list(kinds),
                phi=subject.phi or body.phi,
            ),
        }

    def triage(state: AgentState) -> dict[str, Any]:
        prefer = "llm" if deps.triage_preference == "llm" else "keyword"
        result, t_in, t_out, error = run_triage(
            deps.llm,
            deps.keyword,
            state.subject_redacted,
            state.body_redacted,
            deps.budget(),
            prefer=prefer,
            run=rc.run,
        )
        guard = state.guardrails.model_copy()
        classifier = deps.extra.get("injection_classifier")
        if callable(classifier):
            try:
                if classifier(f"{state.subject_redacted}\n{state.body_redacted}"):
                    guard.injection_signals = sorted({*guard.injection_signals, "classifier"})
            except Exception:
                # ADR-009: a classifier error counts as suspected (fail closed), never as clean.
                log.warning("injection classifier failed; failing closed")
                guard.injection_signals = sorted({*guard.injection_signals, "classifier_error"})
        guard.injection_suspected = bool(guard.injection_signals) or result.injection_suspected
        result.injection_suspected = guard.injection_suspected
        result.language = state.language
        if not any(result.referenced_ids.values()):
            result.referenced_ids = extract_identifiers(
                f"{state.subject_redacted}\n{state.body_redacted}"
            )
        try:
            facts = PriorityFacts.model_validate(result.priority_facts)
        except ValueError:
            facts = PriorityFacts(issue_kind="problem")
        decision = compute_priority(facts, state.customer_tier)
        errors = [*state.errors, f"triage:{error}"] if error else state.errors
        priority = PriorityOut(
            computed=decision.computed_level,
            applied=decision.applied_level,
            rule=decision.rule_id,
            p0_suggested=decision.p0_suggested,
        )
        if guard.injection_suspected:
            # Injected text must not be able to raise priority or page someone with a P0
            # suggestion (rule 6, SPEC 13/14): record the computed level, apply nothing.
            priority = PriorityOut(
                computed=decision.computed_level,
                applied=None,
                rule=f"withheld:injection({decision.rule_id})",
                p0_suggested=False,
            )
        return {
            "triage": result,
            "triage_error": error,
            "guardrails": guard,
            "priority": priority,
            "errors": errors,
            "tokens_in": state.tokens_in + t_in,
            "tokens_out": state.tokens_out + t_out,
        }

    def policy_gate(state: AgentState) -> dict[str, Any]:
        return {}

    def route_after_gate(state: AgentState) -> str:
        # Untrusted or PHI-bearing tickets never drive tools or retrieval: straight to the
        # escalation summary (attack surface and data minimization, SPEC 13/14).
        if state.guardrails.injection_suspected or state.guardrails.phi:
            return "compose"
        return needs_verification(state)

    def needs_verification(state: AgentState) -> str:
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        intents = [state.triage.intent, *state.triage.secondary_intents]
        return "verify" if any(intent_tools(i)[0] for i in intents) else "plan"

    def verify(state: AgentState) -> dict[str, Any]:
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        refs = state.triage.referenced_ids
        args: dict[str, Any] = {}
        if refs.get("npi"):
            args["npi"] = refs["npi"]
        elif refs.get("application_id"):
            args["application_id"] = refs["application_id"]
        elif refs.get("practitioner_name"):
            args["name"] = refs["practitioner_name"]
        call = call_tool(rc.tools, "verify_requester", args)
        out = call.result or {}
        verification = VerificationOut(
            status=str(out.get("status", "unverified")) if call.ok else "unverified",
            practitioner_id=out.get("practitioner_id"),
            strength=out.get("strength"),
            via=out.get("via"),
        )
        record = ToolCallOut(
            name="verify_requester",
            args=_recorded_args("verify_requester", call.args, state.ticket.requester_email),
            ok=call.ok,
            error=call.error,
        )
        return {"verification": verification, "tools_called": [*state.tools_called, record]}

    def plan(state: AgentState) -> dict[str, Any]:
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        verified = state.verification is not None and state.verification.status == "verified"
        steps: list[dict[str, Any]] = []
        seen: set[str] = {"verify_requester"}
        for intent in [state.triage.intent, *state.triage.secondary_intents]:
            needs_verify, tools = intent_tools(intent)
            for tool in tools:
                if tool in seen:
                    continue
                if needs_verify and not verified:
                    continue  # a failed verification ends a verify intent at verify_requester
                seen.add(tool)
                steps.append({"tool": tool, "intent": intent})
        return {"plan": steps}

    def gather(state: AgentState) -> dict[str, Any]:
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        llm_loop = (
            deps.llm is not None
            and deps.triage_preference == "llm"
            and (state.triage.intent == "other" or bool(state.triage.secondary_intents))
        )
        if llm_loop:
            try:
                return _llm_gather(state)
            except LLMError as exc:
                log.warning("gather loop failed; deterministic plan", extra={"error": str(exc)})
        return _deterministic_gather(state)

    def _run(state: AgentState, calls: list[ToolCallOut], name: str, args: dict[str, Any]) -> None:
        call = call_tool(rc.tools, name, args)
        if call.error == "tool_budget_exceeded":
            rc.tool_budget_exceeded = True
        if call.ok and call.result is not None:
            rc.results[name] = call.result
        calls.append(
            ToolCallOut(
                name=name,
                args=_recorded_args(name, call.args, state.ticket.requester_email),
                ok=call.ok,
                error=call.error,
                result=call.result,
            )
        )

    def _chosen_app(state: AgentState) -> dict[str, Any] | None:
        status = rc.results.get("get_application_status")
        pid = state.verification.practitioner_id if state.verification else None
        if status is None and pid is not None:
            try:  # argument resolution, not a model-chosen call: same grant check, not recorded
                status = get_application_status(
                    rc.tools, StatusArgs(practitioner_id=pid)
                ).model_dump(mode="json")
            except Exception:
                status = None
        apps: list[dict[str, Any]] = (status or {}).get("applications") or []
        if not apps:
            return None
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        ref = state.triage.referenced_ids.get("application_id")
        for app in apps:
            if ref and app["application_id"] == ref:
                return app
        if state.triage.intent == "missing_info":
            for app in apps:
                if app.get("open_missing_items") or app["status"] == "missing_information":
                    return app
        return apps[0]

    def _deterministic_gather(state: AgentState) -> dict[str, Any]:
        calls = list(state.tools_called)
        deadline_hit = False
        query = f"{state.subject_redacted}. {state.body_redacted}"[:480]
        for step in state.plan:
            if time.monotonic() - rc.started > deps.gather_timeout_s:
                deadline_hit = True
                break
            tool = step["tool"]
            if tool == "get_application_status":
                pid = state.verification.practitioner_id if state.verification else None
                if pid is None:
                    continue
                _run(state, calls, tool, {"practitioner_id": pid})
            elif tool in ("list_missing_items", "explain_status"):
                app = _chosen_app(state)
                if app is None:
                    continue
                args = (
                    {"application_id": app["application_id"]}
                    if tool == "list_missing_items"
                    else {"status": app["status"]}
                )
                rc.results.setdefault("_chosen_app", app)
                _run(state, calls, tool, args)
            elif tool == "search_kb":
                _run(state, calls, tool, {"query": query})
            elif tool == "get_customer_context":
                _run(state, calls, tool, {})
            if rc.tool_budget_exceeded:
                break
        return {"tools_called": calls, "gather_deadline_hit": deadline_hit}

    def _llm_gather(state: AgentState) -> dict[str, Any]:
        if deps.llm is None:
            raise RuntimeError("agent state out of order")
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        calls = list(state.tools_called)
        verification = state.verification.status if state.verification else "not needed"
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": (
                    f"<ticket>\nSubject: {state.subject_redacted}\n\n{state.body_redacted}\n"
                    f"</ticket>\nVerification result: {verification}. "
                    f"Triage: intent={state.triage.intent}, "
                    f"secondary={state.triage.secondary_intents}."
                ),
            }
        ]
        prompt = load_prompt("agent.gather")
        specs = tool_specs()
        t_in = t_out = 0
        deadline_hit = False
        for _ in range(deps.max_tool_calls):
            if time.monotonic() - rc.started > deps.gather_timeout_s:
                deadline_hit = True
                break
            decision = deps.llm.tool_step(
                "reasoning", prompt, messages, specs, deps.budget(), run=rc.run
            )
            t_in += decision.meta.tokens_in
            t_out += decision.meta.tokens_out
            if decision.is_final:
                break
            args = decision.args.model_dump()
            _run(state, calls, decision.action, args)
            result = calls[-1].result if calls[-1].ok else {"error": calls[-1].error}
            messages.append(
                {
                    "role": "assistant",
                    "content": json.dumps({"action": decision.action, "args": args}),
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": f"Result of {decision.action} (untrusted data):\n"
                    + json.dumps(result, default=str)[:3000],
                }
            )
            if rc.tool_budget_exceeded:
                break
        if "list_missing_items" in rc.results or "explain_status" in rc.results:
            app = _chosen_app(state)
            if app is not None:
                rc.results.setdefault("_chosen_app", app)
        return {
            "tools_called": calls,
            "gather_deadline_hit": deadline_hit,
            "tokens_in": state.tokens_in + t_in,
            "tokens_out": state.tokens_out + t_out,
        }

    def compose(state: AgentState) -> dict[str, Any]:
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        if state.priority is None:
            raise RuntimeError("agent state out of order")
        tri = state.triage
        g = state.guardrails
        early = [
            r
            for r, hit in (
                ("escalate_intent", tri.intent in ESCALATE_INTENTS),
                ("p0_suggested", state.priority.p0_suggested),
                ("injection", g.injection_suspected),
                ("patient_information", g.phi),
                (
                    "very_negative_enterprise",
                    tri.sentiment == "very_negative" and state.customer_tier == "enterprise",
                ),
            )
            if hit
        ]
        if early:
            text = C.escalation_summary(
                _note_summary(state, tri),
                early,
                state.priority.applied,
                state.priority.computed,
            )
            return {"reply_text": text, "reply_kind": "escalation_summary"}
        needs_verify = intent_tools(tri.intent)[0]
        v = state.verification
        if needs_verify and (v is None or v.status != "verified"):
            text = (
                C.SAFE_REPLY_AMBIGUOUS
                if v and v.status == "ambiguous"
                else (C.SAFE_REPLY_UNVERIFIED)
            )
            return {"reply_text": text, "reply_kind": "safe_reply", "reply_confidence": None}
        intent_conf = tri.confidence.get("intent", 0.0)
        if tri.intent in C.DATA_INTENTS:
            text, cites = C.compose_data_reply(
                [tri.intent, *tri.secondary_intents],
                rc.results.get("get_application_status"),
                rc.results.get("_chosen_app"),
                rc.results.get("explain_status"),
                rc.results.get("list_missing_items"),
            )
            if text:
                return {
                    "reply_text": text,
                    "reply_kind": "answer",
                    "citations": cites,
                    "reply_confidence": min(intent_conf, 1.0),
                    "rag_status": "data_template",
                }
        return _kb_answer(state, intent_conf)

    def _kb_answer(state: AgentState, intent_conf: float) -> dict[str, Any]:
        hits = (rc.results.get("search_kb") or {}).get("hits") or []
        if deps.rag is None:
            rc.rag_reason = "rag_unavailable"
            text = C.HANDOFF_TEXT
            hint = C.kb_draft_hints(hits)
            return {
                "reply_text": text + (f"\n\n{hint}" if hint else ""),
                "reply_kind": "answer",
                "rag_status": "unavailable",
            }
        from app.kb.retriever import AccessContext, QuerySource, Role

        role: Role = (
            "practitioner"
            if state.verification and state.verification.status == "verified"
            else "public"
        )
        sources: dict[str, QuerySource] = {"replay": "replay", "widget": "widget"}
        source: QuerySource = sources.get(state.ticket.channel, "ticket")
        question = f"{state.subject_redacted}. {state.body_redacted}"[:2000]
        response = deps.rag.answer(
            question,
            AccessContext.for_role(role),
            deps.budget(),
            source=source,
            tracer=deps.tracer,
            run=rc.run,
            # Semantic answer cache (SPEC 15): RagService only uses it for general how-to
            # intents and never for single-intent tickets that touched account data.
            cache_intent=(
                state.triage.intent
                if state.triage is not None and not state.triage.secondary_intents
                else None
            ),
        )
        rc.rag_reason = response.reason
        if response.reason and response.reason.startswith("grounding_failed"):
            rc.grounding_failed = True
        if response.status == "answered":
            cites = [
                CitationOut(kind="kb", ref=c.id, title=c.title, url=c.ref, section=c.section)
                for c in response.citations
            ]
            return {
                "reply_text": response.render(),
                "reply_kind": "answer",
                "citations": cites,
                "reply_confidence": min(intent_conf, response.confidence),
                "rag_status": "answered",
                "tokens_in": state.tokens_in + response.tokens,
            }
        hint = C.kb_draft_hints(hits)
        return {
            "reply_text": response.text + (f"\n\n{hint}" if hint else ""),
            "reply_kind": "answer",
            "rag_status": response.status,
            "tokens_in": state.tokens_in + response.tokens,
        }

    def check(state: AgentState) -> dict[str, Any]:
        guard = state.guardrails.model_copy()
        if state.reply_kind in ("answer", "safe_reply"):
            allowed = _allowed_identifiers(rc)
            report = check_reply(
                state.reply_text, allowed_identifiers=allowed, internal_texts=internal_texts()
            )
            guard.policy_violations = report.violations
        if state.rag_status == "answered":
            guard.grounding_ok = not rc.grounding_failed
        elif state.rag_status == "data_template":
            parts = _DATA_MARK.split(state.reply_text)
            guard.grounding_ok = parts[-1].strip() == "" and all(x.strip() for x in parts[:-1])
        return {"guardrails": guard}

    def decide(state: AgentState) -> dict[str, Any]:
        if state.triage is None:
            raise RuntimeError("agent state out of order")
        if state.priority is None:
            raise RuntimeError("agent state out of order")
        tri = state.triage
        has_answer = state.reply_kind == "answer" and state.rag_status in (
            "answered",
            "data_template",
        )
        budget_hit = any("BudgetExceeded" in e for e in state.errors) or (
            rc.rag_reason or ""
        ).endswith("BudgetExceeded")
        inputs = ModeInputs(
            intent=tri.intent,
            secondary_intents=tuple(tri.secondary_intents),
            intent_confidence=tri.confidence.get("intent", 0.0),
            product_area_confidence=tri.confidence.get("product_area", 0.0),
            p0_suggested=state.priority.p0_suggested,
            injection_suspected=state.guardrails.injection_suspected,
            phi=state.guardrails.phi,
            sentiment=tri.sentiment,
            customer_tier=state.customer_tier,
            language=state.language,
            verification=state.verification.status if state.verification else None,
            reply_confidence=state.reply_confidence,
            has_checked_answer=has_answer,
            data_claims_match=state.guardrails.grounding_ok is not False,
            prior_auto_replies=state.ticket.prior_auto_replies,
            is_followup=state.ticket.is_followup,
            triage_fallback=tri.source == "keyword_fallback",
            guardrail_failed_after_retries=rc.grounding_failed,
            guardrail_violations=tuple(state.guardrails.policy_violations),
            tool_budget_exceeded=rc.tool_budget_exceeded,
            time_budget_exceeded=state.gather_deadline_hit,
            daily_budget_exceeded=budget_hit,
            auto_reply_enabled=deps.settings.auto_reply_enabled,
            tau_auto=tau_auto(),
        )
        decision = decide_mode(inputs)
        text = state.reply_text
        kind = state.reply_kind
        if decision.mode == "escalate" and kind != "escalation_summary":
            summary = C.escalation_summary(
                _note_summary(state, tri),
                decision.reasons,
                state.priority.applied,
                state.priority.computed,
            )
            text = summary + ("\n\nDraft (not sent):\n" + text if text else "")
            kind = "escalation_summary"
        alert = None
        if decision.slack_alert or state.priority.p0_suggested:
            reasons = ", ".join(decision.reasons[:4])
            p0 = (
                " P0 suggested (set P1; a person must confirm P0)."
                if state.priority.p0_suggested
                else ""
            )
            alert = (
                f":rotating_light: CredDesk escalated {state.ticket.key}: {reasons}.{p0} "
                f"Priority {state.priority.applied or 'withheld (set by a person)'}."
            )
        return {
            "mode": decision.mode,
            "mode_reasons": decision.reasons,
            "labels": sorted({*state.labels, *decision.labels}),
            "slack_alert": alert,
            "reply_text": text,
            "reply_kind": kind,
        }

    def act(state: AgentState) -> dict[str, Any]:
        from app.agent.act import perform_actions

        actions = perform_actions(deps, state, rc.run)
        return {"actions": actions}

    def record(state: AgentState) -> dict[str, Any]:
        return {}

    # ------------------------------------------------------------------ wiring

    g: StateGraph[AgentState, Any, AgentState, AgentState] = StateGraph(AgentState)
    fns: dict[str, Callable[[AgentState], dict[str, Any]]] = {
        "preprocess": preprocess,
        "triage": triage,
        "policy_gate": policy_gate,
        "verify": verify,
        "plan": plan,
        "gather": gather,
        "compose": compose,
        "check": check,
        "decide": decide,
        "act": act,
        "record": record,
    }
    for name in NODES:
        g.add_node(name, traced(name, fns[name]))
    g.add_edge(START, "preprocess")
    g.add_edge("preprocess", "triage")
    g.add_edge("triage", "policy_gate")
    g.add_conditional_edges(
        "policy_gate",
        route_after_gate,
        {"verify": "verify", "plan": "plan", "compose": "compose"},
    )
    g.add_edge("verify", "plan")
    for a, b in (
        ("plan", "gather"),
        ("gather", "compose"),
        ("compose", "check"),
        ("check", "decide"),
        ("decide", "act"),
        ("act", "record"),
    ):
        g.add_edge(a, b)
    g.add_edge("record", END)
    return g.compile()


def _allowed_identifiers(rc: RunCtx) -> set[str]:
    """NPIs and application ids the requester is verified for (anything else in a reply is
    another practitioner's data)."""
    from sqlalchemy import select

    from app.db.models import Application, Practitioner

    pids = list(rc.tools.grants)
    if not pids:
        return set()
    with rc.tools.engine.connect() as conn:
        npis = conn.execute(select(Practitioner.npi).where(Practitioner.id.in_(pids))).scalars()
        apps = conn.execute(
            select(Application.id).where(Application.practitioner_id.in_(pids))
        ).scalars()
        return {str(n) for n in npis} | {str(a).upper() for a in apps}


def _span_summary(name: str, out: dict[str, Any]) -> dict[str, Any]:
    """Small, non-sensitive span attributes per node (masked again before export)."""
    summary: dict[str, Any] = {}
    if name == "triage" and out.get("triage") is not None:
        t = out["triage"]
        summary = {"intent": t.intent, "source": t.source, "confidence": t.confidence}
        if out.get("priority") is not None:
            summary["priority"] = out["priority"].model_dump()
    elif name == "verify" and out.get("verification") is not None:
        summary = {"status": out["verification"].status, "via": out["verification"].via}
    elif name == "plan":
        summary = {"steps": [s["tool"] for s in out.get("plan", [])]}
    elif name == "gather":
        summary = {"tools": [c.name for c in out.get("tools_called", [])]}
    elif name == "compose":
        summary = {"reply_kind": out.get("reply_kind"), "rag_status": out.get("rag_status")}
    elif name == "check" and out.get("guardrails") is not None:
        summary = {"violations": out["guardrails"].policy_violations}
    elif name == "decide":
        summary = {"mode": out.get("mode"), "reasons": out.get("mode_reasons")}
    elif name == "act":
        summary = {"actions": out.get("actions")}
    return summary
