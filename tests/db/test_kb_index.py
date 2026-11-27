"""Incremental indexing against Postgres + pgvector (FakeEmbedder, no network)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db.models import KbChunk, KbDocument, KbIndexGeneration, KbIndexRun
from app.integrations.embeddings.base import FakeEmbedder
from app.kb.chunker import ChunkParams
from app.kb.health import check_kb_health
from app.kb.indexer import IndexConfigMismatch, Indexer
from app.kb.ingest import document_id, ingest_markdown
from app.kb.sources import MarkdownConfig, SourceConfig, SourcesFile, sync_sources
from tests.conftest import make_settings

PARAMS = ChunkParams(120, 0.15)


def source() -> SourceConfig:
    return SourceConfig(
        id="docs",
        name="Docs",
        source_type="authored_markdown",
        location="docs/",
        owner="tests",
        audience="external",
        sensitivity="public",
        approval_status="approved",
        trust_level="synthetic",
        version=1,
        markdown=MarkdownConfig(path="kbdocs"),
    )


def write(root: Path, name: str, title: str, body: str) -> None:
    folder = root / "kbdocs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(f"---\ntitle: {title}\n---\n\n{body}\n", encoding="utf-8")


def seed(engine: Engine, root: Path) -> SourceConfig:
    src = source()
    sync_sources(engine, SourcesFile(version=1, sources=[src]))
    write(
        root,
        "status.md",
        "Application statuses",
        "## Pending\n\n" + "An application stays pending while documents are missing. " * 12,
    )
    write(
        root,
        "upload.md",
        "Uploading documents",
        "## Steps\n\n1. Open the application.\n2. Click Upload.\n3. Choose a PDF under 10 MB.",
    )
    write(
        root,
        "caqh.md",
        "CAQH re-attestation",
        "Re-attest your CAQH profile every 120 days so payers see current data.",
    )
    ingest_markdown(engine, src, root=root, data_dir=root / "data")
    return src


def count(engine: Engine, model: type, *where: object) -> int:
    with Session(engine) as session:
        return int(session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


def test_second_run_embeds_nothing(engine: Engine, tmp_path: Path) -> None:
    seed(engine, tmp_path)
    embedder = FakeEmbedder()
    first = Indexer(engine, embedder, PARAMS).run()
    assert first.status == "ok"
    assert first.chunks_embedded > 0
    assert first.kb_version == 1
    embedded_before = len(embedder.embedded)

    second = Indexer(engine, embedder, PARAMS).run()
    assert second.chunks_embedded == 0
    assert second.docs_unchanged == second.docs_seen == 3
    assert second.kb_version == 1  # nothing changed, no bump
    assert len(embedder.embedded) == embedded_before
    with Session(engine) as session:
        runs = session.scalars(select(KbIndexRun).order_by(KbIndexRun.started_at)).all()
        assert [r.status for r in runs] == ["ok", "ok"]


def test_only_the_changed_document_is_re_embedded(engine: Engine, tmp_path: Path) -> None:
    src = seed(engine, tmp_path)
    embedder = FakeEmbedder()
    Indexer(engine, embedder, PARAMS).run()
    embedder.embedded.clear()

    write(
        tmp_path,
        "caqh.md",
        "CAQH re-attestation",
        "Re-attest your CAQH profile every 120 days. Authorize each health plan to view it.",
    )
    ingest_markdown(engine, src, root=tmp_path, data_dir=tmp_path / "data")
    report = Indexer(engine, embedder, PARAMS).run()
    assert report.docs_written == 1
    assert report.docs_unchanged == 2
    assert embedder.embedded
    assert all("Authorize each health plan" in t for t in embedder.embedded)
    assert report.kb_version == 2


def test_removed_document_chunks_are_deactivated(engine: Engine, tmp_path: Path) -> None:
    src = seed(engine, tmp_path)
    Indexer(engine, FakeEmbedder(), PARAMS).run()
    (tmp_path / "kbdocs" / "upload.md").unlink()
    ingest_markdown(engine, src, root=tmp_path, data_dir=tmp_path / "data")
    report = Indexer(engine, FakeEmbedder(), PARAMS).run()
    assert report.docs_deactivated == 1
    upload = document_id("docs", "kbdocs/upload.md")
    assert count(engine, KbChunk, KbChunk.document_id == upload, KbChunk.active.is_(True)) == 0


def test_dry_run_writes_nothing_and_calls_no_embedder(engine: Engine, tmp_path: Path) -> None:
    seed(engine, tmp_path)
    embedder = FakeEmbedder()
    report = Indexer(engine, embedder, PARAMS).run("dry_run")
    assert report.status == "planned"
    assert report.chunks_to_embed > 0
    assert report.estimated_tokens > 0
    assert embedder.calls == 0
    assert count(engine, KbChunk) == 0
    assert count(engine, KbIndexGeneration) == 0
    assert count(engine, KbIndexRun) == 0


def test_wrong_dimensions_are_rejected(engine: Engine, tmp_path: Path) -> None:
    with pytest.raises(IndexConfigMismatch):
        Indexer(engine, FakeEmbedder(dim=384), PARAMS)
    seed(engine, tmp_path)
    Indexer(engine, FakeEmbedder(), PARAMS).run()
    with engine.begin() as conn:
        cid = conn.execute(text("SELECT id FROM kb_chunks LIMIT 1")).scalar_one()
    vec = "[" + ",".join(["0.1"] * 384) + "]"
    with pytest.raises(DBAPIError), engine.begin() as conn:
        conn.execute(
            text("UPDATE kb_chunks SET embedding = CAST(:v AS vector) WHERE id = :id"),
            {"v": vec, "id": cid},
        )


def test_config_change_needs_a_new_generation_and_swaps_atomically(
    engine: Engine, tmp_path: Path
) -> None:
    seed(engine, tmp_path)
    Indexer(engine, FakeEmbedder(), PARAMS).run()
    other = FakeEmbedder(model="other-model")
    with pytest.raises(IndexConfigMismatch):
        Indexer(engine, other, PARAMS).run()
    shadow = Indexer(engine, other, PARAMS).run("full")
    with Session(engine) as session:
        rows = session.execute(select(KbIndexGeneration.name, KbIndexGeneration.status)).all()
    statuses = {name: status for name, status in rows}
    assert statuses[shadow.generation or ""] == "building"
    assert list(statuses.values()).count("active") == 1

    Indexer(engine, other, PARAMS).run("full", activate=True)
    with Session(engine) as session:
        active = session.scalars(
            select(KbIndexGeneration).where(KbIndexGeneration.status == "active")
        ).all()
    assert len(active) == 1
    assert active[0].embedding_model == "other-model"


def test_rebuild_with_same_embedding_config_reuses_the_cache(
    engine: Engine, tmp_path: Path
) -> None:
    seed(engine, tmp_path)
    embedder = FakeEmbedder()
    Indexer(engine, embedder, PARAMS).run()
    embedder.embedded.clear()
    report = Indexer(engine, embedder, PARAMS).run("full", activate=True)
    assert report.chunks_embedded == 0
    assert report.cache_hits > 0
    assert embedder.embedded == []


def test_indexes_and_operator_class_exist(engine: Engine) -> None:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'kb_chunks'")
        ).all()
    defs = {name: definition for name, definition in rows}
    assert "USING hnsw (embedding vector_cosine_ops)" in defs["ix_kb_chunks_embedding_hnsw"]
    assert "USING gin (tsv)" in defs["ix_kb_chunks_tsv"]


def test_health_check(engine: Engine, tmp_path: Path) -> None:
    settings = make_settings(embeddings_provider="fake")
    before = check_kb_health(engine, settings)
    assert not before.vector_enabled
    assert any("no active serving" in p for p in before.problems)
    seed(engine, tmp_path)
    Indexer(engine, FakeEmbedder(), PARAMS).run()
    after = check_kb_health(engine, settings)
    assert after.vector_enabled, after.problems
    assert after.column_dim == 1024
    with Session(engine) as session:
        assert session.get(KbDocument, document_id("docs", "kbdocs/status.md")) is not None
