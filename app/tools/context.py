"""Tool execution context: who is asking (decided server-side), what they may see, and the
per-run call budget. The LLM never sees or changes this object (CLAUDE.md rules 2 and 8)."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from sqlalchemy import Engine

if TYPE_CHECKING:
    from app.kb.retriever import Retriever
    from app.tracing.base import RunHandle, Tracer

Channel = Literal["widget", "portal", "email", "api", "mcp", "replay"]
Strength = Literal["weak", "strong"]

DEFAULT_MAX_CALLS = 6  # SPEC §12: gather budget of 6 tool calls per run


class ToolError(Exception):
    """A tool refused or failed. `code` is stable and safe to show to the model."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class ToolBudgetExceeded(ToolError):
    def __init__(self) -> None:
        super().__init__("tool_budget_exceeded", "the per-run tool-call budget is spent")


@dataclass
class Grant:
    """A verified right to read one practitioner's data, created only by verify_requester."""

    practitioner_id: int
    role: Literal["practitioner", "provider_admin"]
    strength: Strength
    via: str


@dataclass
class ToolContext:
    engine: Engine
    requester_email: str | None
    channel: Channel
    retriever: Retriever | None = None
    # Widget sessions are authenticated by the (demo) login, so verification there is strong.
    session_authenticated: bool = False
    kb_role: Literal["public", "practitioner", "provider_admin", "agent"] = "public"
    max_calls: int = DEFAULT_MAX_CALLS
    tracer: Tracer | None = None
    run: RunHandle | None = None
    grants: dict[int, Grant] = field(default_factory=dict)
    calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def charge(self) -> None:
        with self._lock:
            if self.calls >= self.max_calls:
                raise ToolBudgetExceeded()
            self.calls += 1

    def grant_for(self, practitioner_id: int) -> Grant:
        grant = self.grants.get(practitioner_id)
        if grant is None:
            # Same code whether or not the practitioner exists: no existence leak.
            raise ToolError("not_authorized", "the requester is not verified for this record")
        return grant

    @property
    def strength(self) -> Strength:
        return "strong" if self.session_authenticated else "weak"
