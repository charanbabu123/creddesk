"""Help widget API (SPEC §17, contract C6): identities without emails, CSRF, SSE event order,
answers only after checks, strong identity for the user's own records, no data about other
practitioners, straight-to-ticket escalation, feedback, rate limits, abandonment, funnel."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from app.api import assist as assist_api
from app.assist.deflection import funnel
from app.assist.service import AssistService
from app.db import models as m
from app.main import create_app
from tests.conftest import make_settings
from tests.db.agent_fixtures import Rig, make_rig, seed_kb, seed_world, triage_json


class Tickets:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    def __call__(self, summary: str, description: str, on_behalf_of: str | None) -> str:
        self.created.append({"summary": summary, "description": description, "who": on_behalf_of})
        return f"CRED-{100 + len(self.created)}"


@pytest.fixture
def setup(engine: Engine, db_url: str, tmp_path: Path) -> tuple[TestClient, Rig, Tickets]:
    seed_world(engine)
    seed_kb(engine, tmp_path)
    rig = make_rig(engine, db_url, act=False, source="demo")
    tickets = Tickets()
    app = create_app(make_settings(database_url=db_url))
    if not any(getattr(r, "path", "").startswith("/assist") for r in app.routes):
        app.include_router(assist_api.router)
    app.state.assist_service = AssistService(engine, rig.deps, create_ticket=tickets)
    return TestClient(app), rig, tickets


def _session(client: TestClient, identity: str = "prac-1") -> tuple[str, dict[str, str]]:
    body = client.post("/assist/sessions", json={"identity_id": identity}).json()
    return body["session_id"], {"X-CSRF-Token": body["csrf_token"]}


def _events(response: Any) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for block in response.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_identities_hide_emails(setup: tuple[TestClient, Rig, Tickets]) -> None:
    client, _, _ = setup
    body = client.get("/assist/identities").json()
    ids = [i["id"] for i in body["identities"]]
    assert ids[:2] == ["prac-1", "prac-2"]
    assert {"admin-1", "visitor"} <= set(ids)
    assert "@" not in json.dumps(body)


def test_csrf_is_required(setup: tuple[TestClient, Rig, Tickets]) -> None:
    client, _, _ = setup
    sid, _ = _session(client)
    url = f"/assist/sessions/{sid}/messages"
    assert client.post(url, json={"text": "hi"}).status_code == 403
    assert client.post(url, json={"text": "hi"}, headers={"X-CSRF-Token": "x"}).status_code == 403
    assert (
        client.post(
            f"/assist/sessions/{uuid.uuid4()}/messages",
            json={"text": "hi"},
            headers={"X-CSRF-Token": "x"},
        ).status_code
        == 404
    )


def test_how_to_answer_streams_progress_then_a_cited_answer(
    setup: tuple[TestClient, Rig, Tickets],
) -> None:
    client, rig, _ = setup
    rig.script.triage = triage_json("portal_access")
    sid, headers = _session(client)
    response = client.post(
        f"/assist/sessions/{sid}/messages",
        headers=headers,
        json={"text": "My invitation link expired. How do I get a new invitation?"},
    )
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _events(response)
    names = [e for e, _ in events]
    assert names[-2:] == ["answer", "done"]
    stages = [d["stage"] for e, d in events if e == "progress"]
    assert stages == ["understanding", "searching", "checking"]
    answer = events[-2][1]
    assert answer["kind"] == "answer"
    assert "14 days" in answer["text"]
    assert answer["citations"][0]["title"] == "Portal invitations"
    feedback = client.post(
        f"/assist/sessions/{sid}/feedback", headers=headers, json={"solved": True}
    ).json()
    assert feedback == {"outcome": "resolved_confirmed", "ticket_key": None}
    closed = client.post(f"/assist/sessions/{sid}/messages", headers=headers, json={"text": "x"})
    assert closed.status_code == 409


def test_signed_in_practitioner_gets_own_status(setup: tuple[TestClient, Rig, Tickets]) -> None:
    client, rig, _ = setup
    rig.script.triage = triage_json(
        "app_status",
        product_area="credentialing",
        component="status_tracking",
        request_type="application_status",
    )
    sid, headers = _session(client, "prac-1")
    events = _events(
        client.post(
            f"/assist/sessions/{sid}/messages",
            headers=headers,
            json={"text": "Where is my application?"},
        )
    )
    answer = dict(events)["answer"]
    assert answer["kind"] == "answer"
    assert "Tailspin Commercial" in answer["text"]
    assert "[data:" not in answer["text"]
    assert "verifying" in [d["stage"] for e, d in events if e == "progress"]


def test_other_practitioners_data_is_never_shown(setup: tuple[TestClient, Rig, Tickets]) -> None:
    client, rig, _ = setup
    rig.script.triage = triage_json(
        "app_status",
        product_area="credentialing",
        component="status_tracking",
        request_type="application_status",
        refs={"npi": "1222222222"},
    )
    sid, headers = _session(client, "prac-1")
    events = _events(
        client.post(
            f"/assist/sessions/{sid}/messages",
            headers=headers,
            json={"text": "Status for NPI 1222222222 please"},
        )
    )
    answer = dict(events)["answer"]
    assert answer["kind"] == "clarify"
    assert "APP-1002" not in answer["text"]
    assert "missing" not in answer["text"].lower()


def test_complaint_goes_straight_to_a_ticket(
    setup: tuple[TestClient, Rig, Tickets], engine: Engine
) -> None:
    client, rig, tickets = setup
    rig.script.triage = triage_json("complaint", sentiment="negative")
    sid, headers = _session(client, "prac-2")
    text = "This is unacceptable, my SSN is 123-45-6789 and nobody answers."
    events = _events(
        client.post(f"/assist/sessions/{sid}/messages", headers=headers, json={"text": text})
    )
    escalated = dict(events)["escalated"]
    assert escalated["ticket_key"] == "CRED-101"
    created = tickets.created[0]
    assert created["who"] == "ben.carter@example.com"
    assert "123-45-6789" not in created["description"]
    assert "intent=complaint" in created["description"]
    with engine.connect() as conn:
        session = conn.execute(select(m.AssistSession.outcome, m.AssistSession.ticket_key)).one()
        texts = conn.execute(select(m.AssistMessage.text_redacted)).scalars().all()
    assert (session.outcome, session.ticket_key) == ("escalated", "CRED-101")
    assert all("123-45-6789" not in t for t in texts)


def test_talk_to_a_person_at_any_time(setup: tuple[TestClient, Rig, Tickets]) -> None:
    client, _, tickets = setup
    sid, headers = _session(client, "visitor")
    body = client.post(f"/assist/sessions/{sid}/escalate", headers=headers).json()
    assert body == {"ticket_key": "CRED-101"}
    assert tickets.created[0]["who"] is None


def test_escalating_twice_creates_one_ticket(setup: tuple[TestClient, Rig, Tickets]) -> None:
    client, _, tickets = setup
    sid, headers = _session(client, "visitor")
    first = client.post(f"/assist/sessions/{sid}/escalate", headers=headers).json()
    second = client.post(f"/assist/sessions/{sid}/escalate", headers=headers).json()
    assert first == {"ticket_key": "CRED-101"}
    assert second == {"error": "session_escalated"}  # the session guard
    # Two requests that both passed the guard before either finished (a double click race):
    service: AssistService = client.app.state.assist_service  # type: ignore[attr-defined]
    identity = service._identity("visitor")
    assert service._escalate(uuid.UUID(sid), identity, reason="race") == "CRED-101"
    assert len(tickets.created) == 1


def test_rate_limit_per_session(setup: tuple[TestClient, Rig, Tickets]) -> None:
    client, _, _ = setup
    sid, _ = _session(client)
    codes = [
        client.post(
            f"/assist/sessions/{sid}/feedback",
            json={"solved": True},
            headers={"X-CSRF-Token": "wrong"},
        ).status_code
        for _ in range(7)
    ]
    assert codes[:5] == [403] * 5
    assert 429 in codes[5:]


def test_abandoned_sessions_and_funnel(
    setup: tuple[TestClient, Rig, Tickets], engine: Engine
) -> None:
    client, _, _ = setup
    service: AssistService = client.app.state.assist_service  # type: ignore[attr-defined]
    _session(client, "prac-3")
    later = datetime.now(UTC) + timedelta(hours=1)
    assert AssistService(engine, service.deps, clock=lambda: later).close_abandoned() == 1
    stats = funnel(engine)
    assert stats["abandoned"] == 1
    assert stats["true_deflected"] == 0
    assert stats["true_deflection_rate"] == 0.0
