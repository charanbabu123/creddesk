"""Knowledge tools: explain_status (from the internal status glossary, rephrased by code) and
search_kb (the shared Phase 2 hybrid retriever, with the audience fixed by the server)."""

from __future__ import annotations

import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.tools.context import ToolContext, ToolError

GLOSSARY_PATH = Path(__file__).resolve().parents[2] / "kb_internal" / "status_glossary.md"
APPLICATION_STATUSES = (
    "draft",
    "missing_information",
    "submitted",
    "in_verification",
    "committee_review",
    "approved",
    "effective",
    "denied",
    "withdrawn",
)
_FIELD = re.compile(r"^- \*\*(Meaning|What happens next|What the provider can do):\*\*\s*(.*)$")


class StatusEntry(BaseModel):
    status: str
    meaning: str
    next_steps: str
    provider_can_do: str


@lru_cache(maxsize=1)
def load_glossary(path: Path = GLOSSARY_PATH) -> dict[str, StatusEntry]:
    entries: dict[str, dict[str, str]] = {}
    current: str | None = None
    field_name: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        if line.startswith("## "):
            name = line[3:].strip()
            current = name if name in APPLICATION_STATUSES else None
            field_name = None
            if current:
                entries[current] = {}
            continue
        if current is None:
            continue
        match = _FIELD.match(line)
        if match:
            field_name = match.group(1)
            entries[current][field_name] = match.group(2).strip()
        elif field_name and line.startswith("  ") and line.strip():
            entries[current][field_name] += " " + line.strip()
        elif not line.strip():
            field_name = None
    out: dict[str, StatusEntry] = {}
    for status, fields in entries.items():
        out[status] = StatusEntry(
            status=status,
            meaning=fields.get("Meaning", ""),
            next_steps=fields.get("What happens next", ""),
            provider_can_do=fields.get("What the provider can do", ""),
        )
    return out


class ExplainArgs(BaseModel):
    status: Literal[
        "draft",
        "missing_information",
        "submitted",
        "in_verification",
        "committee_review",
        "approved",
        "effective",
        "denied",
        "withdrawn",
    ]


class ExplainResult(BaseModel):
    status: str
    meaning: str
    next_steps: str
    provider_can_do: str


def explain_status(ctx: ToolContext, args: ExplainArgs) -> ExplainResult:
    entry = load_glossary().get(args.status)
    if entry is None:
        raise ToolError("unknown_status")
    return ExplainResult(**entry.model_dump())


class SearchArgs(BaseModel):
    query: str = Field(min_length=2, max_length=500)
    k: int = Field(default=6, ge=1, le=10)


class KbHit(BaseModel):
    chunk_id: str
    url: str
    title: str
    section: str | None
    text: str
    score: float
    updated_at: datetime | None


class SearchResult(BaseModel):
    hits: list[KbHit]
    kb_version: int | None
    degraded: bool


def search_kb(ctx: ToolContext, args: SearchArgs) -> SearchResult:
    """The audience comes from the server-side role (SPEC §4.8 of the plan): a model argument can
    never widen it, so internal content can't leak to an external requester."""
    from app.kb.retriever import AccessContext, QuerySource

    if ctx.retriever is None:
        raise ToolError("kb_unavailable")
    access = AccessContext.for_role(ctx.kb_role)
    sources: dict[str, QuerySource] = {"widget": "widget", "mcp": "mcp", "replay": "replay"}
    source: QuerySource = sources.get(ctx.channel, "ticket")
    result = ctx.retriever.search(
        args.query, access, top_k=args.k, source=source, tracer=ctx.tracer, run=ctx.run
    )
    return SearchResult(
        hits=[
            KbHit(
                chunk_id=h.chunk_id,
                url=h.ref,
                title=h.title,
                section=h.section_title,
                text=h.text,
                score=round(h.rrf_score, 6),
                updated_at=h.updated_at,
            )
            for h in result.hits
        ],
        kb_version=result.kb_version,
        degraded=result.degraded,
    )
