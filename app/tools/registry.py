"""The single source of truth for LLM-callable tools (SPEC §12). Every call goes through
`call_tool`: name allow-list, Pydantic argument validation, the per-run budget, a timeout, output
validation, and a span. All tools are read-only; side effects live in app/agent/act.py."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from app.integrations.llm.client import ToolSpec
from app.tools.context import ToolContext, ToolError
from app.tools.credentialing import (
    CustomerArgs,
    MissingArgs,
    StatusArgs,
    VerifyArgs,
    get_application_status,
    get_customer_context,
    list_missing_items,
    verify_requester,
)
from app.tools.knowledge import ExplainArgs, SearchArgs, explain_status, search_kb

log = logging.getLogger(__name__)

TOOL_TIMEOUT_S = 15.0
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tool")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[ToolContext, Any], BaseModel]

    def spec(self) -> ToolSpec:
        return ToolSpec(name=self.name, description=self.description, args_model=self.args_model)


TOOLS: dict[str, Tool] = {
    t.name: t
    for t in (
        Tool(
            "verify_requester",
            "Check whether the requester may see a practitioner's data. Pass the NPI, application "
            "id or practitioner name mentioned in the ticket, if any.",
            VerifyArgs,
            verify_requester,
        ),
        Tool(
            "get_application_status",
            "Applications and per-plan statuses for a practitioner the requester is verified for.",
            StatusArgs,
            get_application_status,
        ),
        Tool(
            "list_missing_items",
            "Open missing items for an application the requester is verified for.",
            MissingArgs,
            list_missing_items,
        ),
        Tool(
            "explain_status",
            "Plain-language meaning and next steps for an application status.",
            ExplainArgs,
            explain_status,
        ),
        Tool("search_kb", "Search the approved knowledge base.", SearchArgs, search_kb),
        Tool(
            "get_customer_context",
            "The requester's organization, tier and account owner from the CRM.",
            CustomerArgs,
            get_customer_context,
        ),
    )
}


@dataclass
class ToolCall:
    name: str
    args: dict[str, Any]
    ok: bool
    result: dict[str, Any] | None
    error: str | None
    latency_ms: int


def tool_specs(names: list[str] | None = None) -> list[ToolSpec]:
    return [TOOLS[n].spec() for n in (names or list(TOOLS))]


def call_tool(ctx: ToolContext, name: str, args: dict[str, Any] | BaseModel) -> ToolCall:
    started = time.perf_counter()
    raw_args = args.model_dump() if isinstance(args, BaseModel) else dict(args or {})
    tool = TOOLS.get(name)
    if tool is None:
        return _done(ctx, ToolCall(name, raw_args, False, None, "unknown_tool", 0), started)
    try:
        ctx.charge()
        parsed = tool.args_model.model_validate(raw_args)
        future = _POOL.submit(tool.fn, ctx, parsed)
        result = future.result(timeout=TOOL_TIMEOUT_S)
        out = result.model_dump(mode="json")
        call = ToolCall(name, parsed.model_dump(mode="json"), True, out, None, 0)
    except ValidationError as exc:
        call = ToolCall(name, raw_args, False, None, f"invalid_args:{exc.error_count()}", 0)
    except ToolError as exc:
        call = ToolCall(name, raw_args, False, None, exc.code, 0)
    except FutureTimeout:
        call = ToolCall(name, raw_args, False, None, "timeout", 0)
    except Exception as exc:  # a tool bug must not crash the run; it routes to a human
        log.exception("tool failed", extra={"tool": name})
        call = ToolCall(name, raw_args, False, None, f"error:{type(exc).__name__}", 0)
    return _done(ctx, call, started)


def _done(ctx: ToolContext, call: ToolCall, started: float) -> ToolCall:
    call.latency_ms = int((time.perf_counter() - started) * 1000)
    if ctx.tracer is not None and ctx.run is not None:
        try:
            with ctx.tracer.span(
                ctx.run,
                f"tool:{call.name}",
                "tool",
                attributes={
                    "args": call.args,
                    "ok": call.ok,
                    "error": call.error,
                    "latency_ms": call.latency_ms,
                    # Result keys only: values may be practitioner data (masked again on export).
                    "result_keys": sorted(call.result or {}),
                },
            ):
                pass
        except Exception:
            log.warning("could not record tool span", extra={"tool": call.name})
    log.info(
        "tool call",
        extra={"tool": call.name, "ok": call.ok, "error": call.error, "ms": call.latency_ms},
    )
    return call
