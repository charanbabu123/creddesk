"""What an eval report must be stamped with, and what attestation compares against (SPEC §21,
§26): prompt hashes, schema_version, graph_version, and the active KB serving generation."""

from __future__ import annotations

import hashlib
import importlib
import logging
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

from app.agent.schemas import load_schema
from app.core.prompts import discover

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[1]
UNKNOWN = "unknown"


def prompt_hashes() -> dict[str, str]:
    return {pid: p.content_hash for pid, p in sorted(discover().items())}


def schema_version() -> int:
    return load_schema().schema_version


def graph_version() -> str:
    """GRAPH_VERSION from app/agent/graph.py (contract C4); "unknown" when it can't be imported."""
    try:
        module = importlib.import_module("app.agent.graph")
    except Exception:
        return UNKNOWN
    value = getattr(module, "GRAPH_VERSION", None)
    return str(value) if value else UNKNOWN


def kb_generation(engine: Engine | None) -> dict[str, Any] | None:
    """The active serving generation, or None when the DB can't be reached."""
    if engine is None:
        return None
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT kb_version, embedding_provider, embedding_model, embedding_revision, "
                    "embedding_dim, chunking_version FROM kb_index_generations "
                    "WHERE purpose = 'serving' AND status = 'active' ORDER BY id DESC LIMIT 1"
                )
            ).first()
    except Exception:
        log.warning("could not read the active KB generation")
        return None
    if row is None:
        return {"kb_version": None, "embedding_model": None, "chunking_version": None}
    return {
        "kb_version": row[0],
        "embedding_model": f"{row[1]}:{row[2]}@{row[3]}/{row[4]}",
        "chunking_version": row[5],
    }


def current_versions(engine: Engine | None) -> dict[str, Any]:
    gen = kb_generation(engine) or {}
    return {
        "prompts": prompt_hashes(),
        "schema_version": schema_version(),
        "graph_version": graph_version(),
        "kb_version": gen.get("kb_version"),
        "embedding_model": gen.get("embedding_model"),
        "chunking_version": gen.get("chunking_version"),
    }


def file_sha(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
