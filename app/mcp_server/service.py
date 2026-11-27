"""Operator-facing MCP tool layer (SPEC §12), plain Python so it is testable without a transport.

Everything is read-only and goes through app/tools/registry.call_tool (validation, budget, spans).
- KB search runs with the internal-agent role (operators may read internal SOPs).
- Practitioner data still needs verification: the caller passes the *requester's* email and an
  identifier, and the same verify_requester rules apply as for a ticket. A grant lives for one
  call only. The MCP caller is never treated as the practitioner.
- `summarize_queue` and `draft_reply` read CredDesk's own tables; `draft_reply` returns text and
  never posts anything to JSM.
Every call is audited in `metric_events` (`mcp_tool_call`, tool name and outcome only, never
arguments, which can hold emails).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, select

from app.db.models import AgentRun, Draft, Ticket
from app.metrics.events import emit_metric
from app.tools.context import ToolContext
from app.tools.registry import ToolCall, call_tool

log = logging.getLogger(__name__)

RetrieverFactory = Callable[[], Any]


def parse_since(value: str | None, now: datetime | None = None) -> datetime:
    """'today' (UTC midnight), '24h', '7d', or an ISO timestamp. Defaults to today."""
    now = now or datetime.now(UTC)
    text = (value or "today").strip().lower()
    if text == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if text[:-1].isdigit() and text[-1] in "hd":
        amount = int(text[:-1])
        return now - (timedelta(hours=amount) if text[-1] == "h" else timedelta(days=amount))
    parsed = datetime.fromisoformat(value or "")
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class McpTools:
    def __init__(self, engine: Engine, retriever_factory: RetrieverFactory | None = None) -> None:
        self.engine = engine
        self._retriever_factory = retriever_factory
        self._retriever: Any = None

    # ------------------------------------------------------------------------ plumbing

    def _ctx(self, requester_email: str | None = None) -> ToolContext:
        if self._retriever is None and self._retriever_factory is not None:
            self._retriever = self._retriever_factory()
        return ToolContext(
            engine=self.engine,
            requester_email=requester_email,
            channel="mcp",
            retriever=self._retriever,
            kb_role="agent",
        )

    def _audit(self, tool: str, ok: bool, error: str | None = None) -> None:
        try:
            emit_metric(self.engine, "mcp_tool_call", labels={"tool": tool, "ok": ok,
                                                              "error": error})  # fmt: skip
        except Exception:
            log.warning("could not audit MCP call", extra={"tool": tool})

    def _out(self, call: ToolCall) -> dict[str, Any]:
        self._audit(call.name, call.ok, call.error)
        if call.ok:
            return {"ok": True, "result": call.result}
        return {"ok": False, "error": call.error}

    def _verified(
        self, requester_email: str, identifiers: dict[str, Any]
    ) -> tuple[ToolContext, ToolCall]:
        ctx = self._ctx(requester_email)
        args = {k: v for k, v in identifiers.items() if v}
        return ctx, call_tool(ctx, "verify_requester", args)

    # --------------------------------------------------------------------------- tools

    def search_kb(self, query: str, k: int = 6) -> dict[str, Any]:
        return self._out(call_tool(self._ctx(), "search_kb", {"query": query, "k": k}))

    def explain_status(self, status: str) -> dict[str, Any]:
        return self._out(call_tool(self._ctx(), "explain_status", {"status": status}))

    def verify_requester(
        self,
        requester_email: str,
        npi: str | None = None,
        application_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        _, call = self._verified(
            requester_email, {"npi": npi, "application_id": application_id, "name": name}
        )
        return self._out(call)

    def get_application_status(
        self,
        requester_email: str,
        npi: str | None = None,
        application_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        ctx, verify = self._verified(
            requester_email, {"npi": npi, "application_id": application_id, "name": name}
        )
        result = verify.result or {}
        if not (verify.ok and result.get("verified")):
            self._audit("get_application_status", False, "not_verified")
            # Same answer whether or not the practitioner exists (no existence leak).
            return {"ok": False, "error": "not_verified"}
        return self._out(
            call_tool(ctx, "get_application_status", {"practitioner_id": result["practitioner_id"]})
        )

    def list_missing_items(
        self,
        requester_email: str,
        application_id: str,
        npi: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        ctx, verify = self._verified(
            requester_email, {"npi": npi, "application_id": application_id, "name": name}
        )
        if not (verify.ok and (verify.result or {}).get("verified")):
            self._audit("list_missing_items", False, "not_verified")
            return {"ok": False, "error": "not_verified"}
        return self._out(call_tool(ctx, "list_missing_items", {"application_id": application_id}))

    def get_customer_context(self, requester_email: str) -> dict[str, Any]:
        return self._out(call_tool(self._ctx(requester_email), "get_customer_context", {}))

    def summarize_queue(self, since: str | None = "today") -> dict[str, Any]:
        start = parse_since(since)
        with self.engine.connect() as conn:
            tickets = conn.execute(
                select(Ticket.key, Ticket.mode, Ticket.priority, Ticket.jsm_status, Ticket.triage)
                .where(Ticket.created_at >= start)
                .order_by(Ticket.created_at)
            ).all()
            runs = (
                conn.execute(select(AgentRun.outcome).where(AgentRun.started_at >= start))
                .scalars()
                .all()
            )
            drafts = (
                conn.execute(select(Draft.mode).where(Draft.created_at >= start)).scalars().all()
            )
        escalations = [
            {
                "ticket_key": t.key,
                "priority": t.priority,
                "status": t.jsm_status,
                "intent": (t.triage or {}).get("intent"),
                # The triage summary is written from redacted text only (SPEC §11).
                "summary": (t.triage or {}).get("summary"),
                "p0_suggested": bool((t.triage or {}).get("p0_suggested")),
            }
            for t in tickets
            if t.mode == "escalate"
        ]
        out = {
            "since": start.isoformat(),
            "tickets": len(tickets),
            "by_mode": dict(Counter(t.mode or "pending" for t in tickets)),
            "by_priority": dict(Counter(t.priority or "unset" for t in tickets)),
            "escalations": escalations,
            "agent_runs": dict(Counter(r or "unknown" for r in runs)),
            "drafts_written": dict(Counter(drafts)),
        }
        self._audit("summarize_queue", True)
        return {"ok": True, "result": out}

    def draft_reply(self, ticket_key: str) -> dict[str, Any]:
        """Run the agent for a ticket and return the reply text. Never posts anything."""
        try:
            from app.agent import service  # lazy: the agent stack is heavy
            from app.core.settings import get_settings

            deps = service.build_agent_deps(get_settings(), source="demo")
            result = service.draft_for_ticket(deps, ticket_key)
        except LookupError:
            self._audit("draft_reply", False, "not_found")
            return {"ok": False, "error": "not_found"}
        except Exception as exc:
            log.warning("draft_reply failed", extra={"error": type(exc).__name__})
            self._audit("draft_reply", False, type(exc).__name__)
            return {"ok": False, "error": "agent_unavailable"}
        self._audit("draft_reply", True)
        return {
            "ok": True,
            "result": {
                "ticket_key": ticket_key,
                "mode": getattr(result, "mode", None),
                "reply_text": getattr(result, "reply_text", ""),
                "citations": [
                    c.model_dump(mode="json") if hasattr(c, "model_dump") else c
                    for c in getattr(result, "citations", [])
                ],
                "posted": False,
            },
        }
