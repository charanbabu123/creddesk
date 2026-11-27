"""Admin and report APIs: admin key enforced, KB-gap report shape, admin search respects the
searched role's access filter. FakeEmbedder (EMBEDDINGS_PROVIDER=fake), no network."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.integrations.embeddings.base import FakeEmbedder
from app.kb.chunker import ChunkParams
from app.kb.indexer import Indexer
from app.kb.ingest import ingest_markdown
from app.kb.sources import MarkdownConfig, SourceConfig, SourcesFile, sync_sources
from app.main import create_app
from tests.conftest import make_settings

KEY = "admin-key-0123456789abcdef"


def _source(source_id: str, folder: str, internal: bool) -> SourceConfig:
    return SourceConfig(
        id=source_id, name=source_id,
        source_type="internal_markdown" if internal else "authored_markdown",
        location=f"{folder}/", owner="tests",
        audience="internal" if internal else "external",
        sensitivity="internal" if internal else "public",
        approval_status="approved",
        trust_level="internal_authored" if internal else "synthetic",
        version=1, markdown=MarkdownConfig(path=folder),
    )  # fmt: skip


@pytest.fixture
def client(engine: Engine, db_url: str, tmp_path: Path) -> TestClient:
    ext, internal = _source("ext", "ext", False), _source("int", "int", True)
    sync_sources(engine, SourcesFile(version=1, sources=[ext, internal]))
    for folder, name, body in (
        ("ext", "upload.md", "Error UPL-102 means the file is larger than 10 MB."),
        ("int", "policy.md", "Escalate legal threats to the escalations queue right away."),
    ):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / name).write_text(f"---\ntitle: {name}\n---\n\n{body}\n", "utf-8")
    for src in (ext, internal):
        ingest_markdown(engine, src, root=tmp_path, data_dir=tmp_path / "data")
    Indexer(engine, FakeEmbedder(), ChunkParams(200, 0.0)).run()
    settings = make_settings(database_url=db_url, admin_api_key=KEY, embeddings_provider="fake")
    return TestClient(create_app(settings))


def test_reports_and_admin_need_the_key(client: TestClient) -> None:
    assert client.get("/reports/kb-gaps").status_code == 401
    assert client.post("/admin/kb/search", json={"query": "x"}).status_code == 401
    bad = {"X-Admin-Key": "wrong-key-0123456789"}
    assert client.get("/reports/kb-gaps", headers=bad).status_code == 401


def test_kb_gap_report(client: TestClient) -> None:
    response = client.get("/reports/kb-gaps", headers={"X-Admin-Key": KEY})
    assert response.status_code == 200
    body = response.json()
    assert body["counts"]["documents_servable"] == 2
    assert {"uncovered_topics", "unanswered_queries", "never_retrieved"} <= body.keys()


def test_admin_search_applies_the_searched_roles_filter(client: TestClient) -> None:
    headers = {"X-Admin-Key": KEY}
    as_practitioner = client.post(
        "/admin/kb/search",
        json={
            "query": "escalate legal threats escalations queue",
            "role": "practitioner",
            "mode": "keyword",
        },
        headers=headers,
    ).json()
    assert all(h["audience"] == "external" for h in as_practitioner["hits"])
    as_agent = client.post(
        "/admin/kb/search",
        json={
            "query": "escalate legal threats escalations queue",
            "role": "agent",
            "mode": "keyword",
        },
        headers=headers,
    ).json()
    assert any(h["audience"] == "internal" for h in as_agent["hits"])
    assert as_agent["hits"][0]["keyword_rank"] == 1


def test_admin_search_validates_input(client: TestClient) -> None:
    headers = {"X-Admin-Key": KEY}
    assert client.post("/admin/kb/search", json={"query": ""}, headers=headers).status_code == 422
    assert (
        client.post(
            "/admin/kb/search", json={"query": "x", "role": "root"}, headers=headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/admin/kb/search", json={"query": "x", "extra": 1}, headers=headers
        ).status_code
        == 422
    )
