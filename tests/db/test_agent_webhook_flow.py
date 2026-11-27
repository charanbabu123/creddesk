"""Webhook -> queue -> handler -> agent, with JSM and Slack faked: a redelivered webhook produces
one set of side effects, CredDesk's own events never trigger a run (loop guard), "agent" adds
human-requested, and a transition to Resolved posts a resolution suggestion."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select

from app.db import models as m
from app.integrations.jsm.base import JSMIssue
from app.main import create_app
from app.queue import handlers
from app.queue.registry import HANDLERS
from app.queue.worker import Worker
from tests.conftest import make_settings
from tests.db.agent_fixtures import ANA, Rig, make_rig, seed_kb, seed_world, triage_json

SECRET = "whsec-test-0123456789"
BOT = "creddesk-bot"


@pytest.fixture
def rig(engine: Engine, db_url: str, tmp_path: Path) -> Iterator[Rig]:
    seed_world(engine)
    seed_kb(engine, tmp_path)
    r = make_rig(engine, db_url)
    r.script.triage = triage_json("portal_access")
    handlers.set_deps_factory(lambda: r.deps)
    yield r
    handlers.set_deps_factory(None)


@pytest.fixture
def client(db_url: str) -> TestClient:
    settings = make_settings(database_url=db_url, jsm_webhook_secret=SECRET, jsm_project_key="CRED")
    app = create_app(settings)
    app.state.jsm_self_account_id = BOT
    return TestClient(app)


def _post(client: TestClient, payload: dict[str, Any], delivery: str) -> Any:
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/jsm",
        content=body,
        headers={
            "x-hub-signature": sig,
            "x-atlassian-webhook-identifier": delivery,
            "content-type": "application/json",
        },
    )


def _created(key: str, author: str = "customer-1") -> dict[str, Any]:
    return {
        "webhookEvent": "jira:issue_created",
        "issue": {"key": key},
        "user": {"accountId": author},
    }


def _drain(engine: Engine) -> int:
    return Worker(engine, HANDLERS, poll_interval_s=0.01).drain()


def _add_issue(rig: Rig, key: str) -> None:
    rig.jsm.add_issue(
        JSMIssue(
            key=key,
            summary="Invitation expired",
            status="Open",
            reporter_email=ANA,
            fields={"description": "The invitation link expired. How do I get a new invitation?"},
        )
    )


def test_duplicate_delivery_has_one_set_of_side_effects(
    rig: Rig, client: TestClient, engine: Engine
) -> None:
    _add_issue(rig, "CRED-21")
    first = _post(client, _created("CRED-21"), "delivery-1")
    second = _post(client, _created("CRED-21"), "delivery-1")
    assert first.status_code == second.status_code == 202
    assert second.json()["status"] == "duplicate"
    assert _drain(engine) == 1
    assert len(rig.jsm.comments["CRED-21"]) == 1
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(m.Job)).scalar_one() == 1
        status = conn.execute(
            select(m.TicketEvent.status).where(m.TicketEvent.source_event_id == "delivery-1")
        ).scalar_one()
    assert status == "processed"
    # A job retry of the same event is a no-op.
    from app.queue.queue import Job

    handlers.handle_jsm_event(
        Job(
            id=0,
            kind="jsm_event",
            attempts=2,
            max_attempts=5,
            idempotency_key="jsm:delivery-1",
            payload={
                "delivery_id": "delivery-1",
                "issue_key": "CRED-21",
                "event": "jira:issue_created",
            },
        )
    )
    assert len(rig.jsm.comments["CRED-21"]) == 1


def test_own_events_never_trigger_a_run(rig: Rig, client: TestClient, engine: Engine) -> None:
    _add_issue(rig, "CRED-22")
    response = _post(client, _created("CRED-22", author=BOT), "delivery-own")
    assert response.json()["reason"] == "own_event"
    assert _drain(engine) == 0
    assert "CRED-22" not in rig.jsm.comments


def test_agent_reply_adds_human_requested_and_no_reply(
    rig: Rig, client: TestClient, engine: Engine
) -> None:
    _add_issue(rig, "CRED-23")
    comment = {
        "webhookEvent": "comment_created",
        "issue": {"key": "CRED-23"},
        "comment": {
            "id": "c1",
            "body": "agent",
            "jsdPublic": True,
            "author": {"accountId": "customer-1"},
        },
    }
    _post(client, comment, "delivery-c1")
    _drain(engine)
    assert "human-requested" in rig.jsm.issues["CRED-23"].labels
    assert "CRED-23" not in rig.jsm.comments


def test_followup_comment_gets_a_draft(rig: Rig, client: TestClient, engine: Engine) -> None:
    _add_issue(rig, "CRED-24")
    _post(client, _created("CRED-24"), "delivery-24")
    _drain(engine)
    comment = {
        "webhookEvent": "comment_created",
        "issue": {"key": "CRED-24"},
        "comment": {
            "id": "c2",
            "body": "The new invitation also expired.",
            "jsdPublic": True,
            "author": {"accountId": "customer-1"},
        },
    }
    _post(client, comment, "delivery-c2")
    _drain(engine)
    notes = rig.jsm.comments["CRED-24"]
    assert [n["internal"] for n in notes] == [False, True]


def test_resolved_transition_posts_a_suggestion(
    rig: Rig, client: TestClient, engine: Engine
) -> None:
    _add_issue(rig, "CRED-25")
    _post(client, _created("CRED-25"), "delivery-25")
    _drain(engine)
    update = {
        "webhookEvent": "jira:issue_updated",
        "issue": {"key": "CRED-25"},
        "user": {"accountId": "agent-7"},
        "changelog": {
            "items": [
                {"field": "status", "fromString": "Waiting for customer", "toString": "Resolved"}
            ]
        },
    }
    _post(client, update, "delivery-25b")
    _drain(engine)
    assert any("resolution suggestion" in c["body"] for c in rig.jsm.comments["CRED-25"])
