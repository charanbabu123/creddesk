"""Admin APIs (admin key required). `POST /admin/kb/search` runs one retrieval with full
provenance, for debugging and the demo. The caller chooses which *role* to search as, so an admin
can check exactly what a practitioner would see; the role's access filter still applies in SQL."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import require_admin
from app.integrations.embeddings.factory import build_embedder
from app.kb.health import check_kb_health
from app.kb.retriever import AccessContext, Retriever

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=1000)
    role: Literal["public", "practitioner", "provider_admin", "agent", "admin"] = "practitioner"
    mode: Literal["hybrid", "vector", "keyword"] | None = None
    k: int = Field(default=6, ge=1, le=20)


@router.post("/kb/search")
def kb_search(body: SearchRequest, request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    engine = request.app.state.engine
    health = check_kb_health(engine, settings)
    embedder = build_embedder(settings) if health.vector_enabled else None
    retriever = Retriever(engine, embedder, vector_enabled=health.vector_enabled)
    result = retriever.search(
        body.query,
        AccessContext.for_role(body.role),
        mode=body.mode,
        top_k=body.k,
        source="admin",
    )
    return {
        "query_redacted": result.query.text,
        "identifiers": result.query.identifiers,
        "live_data_signals": result.query.live_signals,
        "injection": sorted(result.query.injection.categories),
        "mode": result.mode,
        "degraded": result.degraded_reason,
        "kb_health": {"vector_enabled": health.vector_enabled, "problems": health.problems},
        "generation_id": result.generation_id,
        "kb_version": result.kb_version,
        "timings_ms": result.timings_ms,
        "hits": [
            h.provenance()
            | {
                "title": h.title,
                "ref": h.ref,
                "section": h.section_title,
                "audience": h.audience,
                "source_id": h.source_id,
                "text": h.text,
            }
            for h in result.hits
        ],
    }


@router.get("/ops/status")
def ops_status(request: Request) -> dict[str, Any]:
    """Operational checks computed now by the API (works while the worker is down)."""
    from app.ops.monitor import status

    return status(request.app.state.engine)
