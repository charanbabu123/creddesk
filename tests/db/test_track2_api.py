"""Metrics pages, assumptions, reports, the status-change simulation + proactive notices, and the
MCP tool layer (in-process; no stdio, no network)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, insert, select, update

from app.api import metrics as metrics_api
from app.api import reports as reports_api
from app.api import simulate as simulate_api
from app.db import models as m
from app.main import create_app
from app.mcp_server.server import build_server
from app.mcp_server.service import McpTools
from app.metrics.pages import PAGES, clear_cache
from app.proactive.notifier import build_notice, check_notice, on_status_change
from tests.conftest import make_settings
from tests.db.track2_helpers import ADMIN_EMAIL, OTHER_EMAIL, PRACTITIONER_EMAIL, seed_world

KEY = "admin-key-0123456789abcdef"
HEADERS = {"X-Admin-Key": KEY}
LABELS = {"measured", "simulated", "synthetic", "assumption", "not_run"}
KINDS = {"kpis", "table", "bar", "line", "text"}
PANEL_KEYS = {"id", "title", "kind", "data_label", "note", "kpis", "columns", "rows", "x",
              "series", "markdown"}  # fmt: skip


def _app(db_url: str) -> FastAPI:
    app = create_app(make_settings(database_url=db_url, admin_api_key=KEY,
                                   embeddings_provider="fake"))  # fmt: skip
    paths = {getattr(r, "path", "") for r in app.routes}
    if "/metrics/pages/{page}" not in paths:
        app.include_router(metrics_api.router)
    if "/admin/simulate/status-change" not in paths:
        app.include_router(simulate_api.router)
    if "/reports/product-intel" not in paths:
        app.include_router(reports_api.router)
    return app


@pytest.fixture
def client(engine: Engine, db_url: str) -> TestClient:
    clear_cache()
    seed_world(engine)
    return TestClient(_app(db_url))


def test_every_page_needs_the_key_and_has_the_contract_shape(client: TestClient) -> None:
    assert client.get("/metrics/pages/overview").status_code == 401
    assert client.get("/metrics/pages/nope", headers=HEADERS).status_code == 404
    for page in PAGES:
        res = client.get(f"/metrics/pages/{page}", headers=HEADERS)
        assert res.status_code == 200, page
        body = res.json()
        assert body["page"] == page
        assert body["title"]
        assert body["generated_at"]
        assert body["panels"], page
        for p in body["panels"]:
            assert set(p) == PANEL_KEYS, (page, p["id"])
            assert p["kind"] in KINDS
            assert p["data_label"] in LABELS
            for k in p["kpis"]:
                assert k["data_label"] in LABELS
                assert k["value"] is not None or k["data_label"] == "not_run"
            if p["data_label"] == "not_run":
                assert p["note"], (page, p["id"])
        text = json.dumps(body)
        assert "bifrost" not in text.lower()


def test_overview_kpis_are_labeled_from_their_sources(client: TestClient, engine: Engine) -> None:
    kpis = {k["label"]: k for k in client.get("/metrics/pages/overview", headers=HEADERS)
            .json()["panels"][0]["kpis"]}  # fmt: skip
    for name in ("Automation rate", "Wrong-auto-reply rate", "True deflection", "Field agreement",
                 "Reopen rate", "SLA attainment (resolution)", "Turnaround (median)",
                 "Cost per ticket", "p95 latency (live/demo runs)"):  # fmt: skip
        assert name in kpis
    assert kpis["Cost per ticket"]["data_label"] == "assumption"
    assert kpis["Reopen rate"]["data_label"] == "not_run"  # no histories in the test DB


def test_assumptions_get_and_put(client: TestClient) -> None:
    items = client.get("/metrics/assumptions", headers=HEADERS).json()["items"]
    keys = {i["key"] for i in items}
    assert "agent_hourly_usd" in keys
    assert all(i["data_label"] == "assumption" for i in items)
    ok = client.put("/metrics/assumptions/agent_hourly_usd", json={"value": 60}, headers=HEADERS)
    assert ok.status_code == 200
    assert ok.json()["value"] == 60
    assert ok.json()["overridden"]
    assert client.put("/metrics/assumptions/agent_hourly_usd", json={"value": -1},
                      headers=HEADERS).status_code == 422  # fmt: skip
    assert client.put("/metrics/assumptions/unknown", json={"value": 1},
                      headers=HEADERS).status_code == 404  # fmt: skip
    assert client.put("/metrics/assumptions/agent_hourly_usd", json={"value": 1}).status_code == (
        401)  # fmt: skip
    cost = next(p for p in client.get("/metrics/pages/cost", headers=HEADERS).json()["panels"]
                if p["id"] == "cost")  # fmt: skip
    assert cost["kpis"][1]["value"] == pytest.approx(12 / 60 * 60)


def test_reports(client: TestClient) -> None:
    assert client.get("/reports/product-intel").status_code == 401
    intel = client.get("/reports/product-intel", headers=HEADERS).json()
    assert set(intel) == {"live", "simulated"}
    support = client.get("/reports/support", headers=HEADERS).json()
    assert support["simulated"]["data_label"] == "simulated"
    assert client.get("/metrics/field-agreement", headers=HEADERS).status_code == 200


def test_status_change_simulation_queues_one_grounded_notice(
    client: TestClient, engine: Engine
) -> None:
    body = {"application_id": "APP-1001", "to_status": "missing_information"}
    assert client.post("/admin/simulate/status-change", json=body).status_code == 401
    res = client.post("/admin/simulate/status-change", json=body, headers=HEADERS)
    assert res.status_code == 200
    out = res.json()
    assert out["simulation"] is True
    assert out["from_status"] == "in_verification"
    assert out["notice"]["status"] == "queued"
    assert out["notice"]["items"] == 2
    with engine.connect() as conn:
        msg = conn.execute(select(m.OutboxMessage.to_email, m.OutboxMessage.body)).one()
        status = conn.execute(select(m.Application.status).where(
            m.Application.id == "APP-1001")).scalar_one()  # fmt: skip
        history = conn.execute(select(m.StatusHistory.to_status)).scalars().all()
    assert status == "missing_information"
    assert history == ["missing_information"]
    assert msg.to_email == PRACTITIONER_EMAIL
    assert "A copy of your active TX license is needed." in msg.body
    assert "Where to upload" in msg.body
    assert "Licenses dea boards" in msg.body
    assert "APP-2002" not in msg.body
    assert "will be approved" not in msg.body
    bad = {"application_id": "APP-9", "to_status": "approved"}
    assert client.post("/admin/simulate/status-change", json=bad, headers=HEADERS).status_code == (
        422)  # fmt: skip
    missing = {"application_id": "APP-999", "to_status": "approved"}
    assert client.post("/admin/simulate/status-change", json=missing,
                       headers=HEADERS).status_code == 404  # fmt: skip


def test_notice_is_idempotent_and_blocked_on_pii(engine: Engine) -> None:
    seed_world(engine)
    first = on_status_change(engine, "APP-1001", "missing_information", source_event_id="e1")
    again = on_status_change(engine, "APP-1001", "missing_information", source_event_id="e1")
    assert (first.status, again.status) == ("queued", "duplicate")
    assert on_status_change(engine, "APP-1001", "approved", source_event_id="e2").status == (
        "not_applicable")  # fmt: skip
    assert on_status_change(engine, "APP-2002", "missing_information",
                            source_event_id="e3").status == "no_open_items"  # fmt: skip
    with engine.begin() as conn:
        conn.execute(update(m.MissingItem).where(m.MissingItem.id == 1).values(
            description="Please confirm SSN 123-45-6789 on the form."))  # fmt: skip
    notice = build_notice(engine, "APP-1001")
    assert notice is not None
    assert "pii" in check_notice(notice)
    blocked = on_status_change(engine, "APP-1001", "missing_information", source_event_id="e4")
    assert blocked.status == "blocked"
    with engine.connect() as conn:
        assert len(conn.execute(select(m.OutboxMessage.id)).all()) == 1


def _mcp(engine: Engine) -> McpTools:
    seed_world(engine)
    return McpTools(engine)


def test_mcp_tools_enforce_verification_without_existence_leaks(engine: Engine) -> None:
    tools = _mcp(engine)
    ok = tools.get_application_status(PRACTITIONER_EMAIL)
    assert ok["ok"]
    assert ok["result"]["applications"][0]["application_id"] == "APP-1001"
    via_admin = tools.get_application_status(ADMIN_EMAIL, npi="1234567893")
    assert via_admin["ok"]
    # A stranger asking about a real practitioner and about a made-up NPI gets the same answer.
    real = tools.get_application_status(OTHER_EMAIL, npi="1234567893")
    fake = tools.get_application_status(OTHER_EMAIL, npi="1111111111")
    assert real == fake == {"ok": False, "error": "not_verified"}
    # An admin can't reach a practitioner they are not linked to.
    assert tools.get_application_status(ADMIN_EMAIL, npi="1987654321")["ok"] is False
    items = tools.list_missing_items(PRACTITIONER_EMAIL, "APP-1001")
    assert items["ok"]
    assert all(i["description"] is None for i in items["result"]["items"])
    assert tools.list_missing_items(PRACTITIONER_EMAIL, "APP-2002")["ok"] is False
    assert tools.explain_status("submitted")["ok"]
    assert tools.search_kb("caqh")["error"] == "kb_unavailable"
    assert tools.get_customer_context(ADMIN_EMAIL)["result"]["tier"] == "enterprise"
    with engine.connect() as conn:
        audited = conn.execute(select(m.MetricEvent.labels).where(
            m.MetricEvent.name == "mcp_tool_call")).scalars().all()  # fmt: skip
    assert audited
    assert all("@" not in json.dumps(a) for a in audited)


def test_mcp_summarize_and_draft_reply(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _mcp(engine)
    with engine.begin() as conn:
        conn.execute(insert(m.Ticket), [
            {"key": "CRED-1", "source": "jsm", "mode": "escalate", "priority": "P1",
             "triage": {"intent": "complaint", "summary": "Angry about delays.",
                        "p0_suggested": True}},
            {"key": "CRED-2", "source": "jsm", "mode": "auto", "priority": "P3", "triage": {}},
        ])  # fmt: skip
    summary = tools.summarize_queue("today")["result"]
    assert summary["tickets"] == 2
    assert summary["by_mode"] == {"escalate": 1, "auto": 1}
    assert summary["escalations"][0]["ticket_key"] == "CRED-1"

    import app.agent.service as service

    class Result:
        mode = "draft"
        reply_text = "Here is a draft."
        citations: tuple[Any, ...] = ()

    monkeypatch.setattr(service, "build_agent_deps", lambda *a, **k: object(), raising=False)
    monkeypatch.setattr(service, "draft_for_ticket", lambda deps, key: Result(), raising=False)
    out = tools.draft_reply("CRED-1")
    assert out["ok"]
    assert out["result"]["posted"] is False
    assert out["result"]["reply_text"] == "Here is a draft."


def test_mcp_server_exposes_read_only_tools(engine: Engine) -> None:
    server = build_server(_mcp(engine))
    listed = asyncio.run(server.list_tools())
    names = {t.name for t in listed}
    assert names == {"search_kb", "explain_status", "verify_requester", "get_application_status",
                     "list_missing_items", "get_customer_context", "summarize_queue",
                     "draft_reply"}  # fmt: skip
    assert all(t.annotations and t.annotations.read_only_hint for t in listed)
    result = asyncio.run(
        server.call_tool("verify_requester", {"requester_email": OTHER_EMAIL, "npi": "1234567893"})
    )
    assert '"verified": false' in str(result)  # fmt: skip
