"""Every refusal path of POST /webhooks/jsm at the HTTP layer, and that none of them stores an
event or enqueues a job (SECURITY.md: previously only duplicate delivery and the loop guard had
endpoint tests)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select

from app.api.webhooks import MAX_BODY_BYTES
from app.db import models as m
from app.main import create_app
from tests.conftest import make_settings

SECRET = "whsec-test-0123456789"


def _client(db_url: str, **overrides: Any) -> TestClient:
    values: dict[str, Any] = {"database_url": db_url, "jsm_webhook_secret": SECRET,
                              "jsm_project_key": "CRED", **overrides}  # fmt: skip
    app = create_app(make_settings(**values))
    app.state.jsm_self_account_id = "creddesk-bot"
    return TestClient(app)


def _event(key: str = "CRED-1", **extra: Any) -> bytes:
    payload = {"webhookEvent": "jira:issue_created", "issue": {"key": key},
               "timestamp": int(time.time() * 1000), **extra}  # fmt: skip
    return json.dumps(payload).encode()


def _post(client: TestClient, body: bytes, delivery: str | None = "d-1",
          secret: str = SECRET) -> Any:  # fmt: skip
    headers = {"content-type": "application/json",
               "x-hub-signature": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256)
               .hexdigest()}  # fmt: skip
    if delivery is not None:
        headers["x-atlassian-webhook-identifier"] = delivery
    return client.post("/webhooks/jsm", content=body, headers=headers)


def _stored(engine: Engine) -> tuple[int, int]:
    with engine.connect() as conn:
        events = conn.execute(select(func.count()).select_from(m.TicketEvent)).scalar_one()
        jobs = conn.execute(select(func.count()).select_from(m.Job)).scalar_one()
    return int(events), int(jobs)


def test_accepted_baseline(engine: Engine, db_url: str) -> None:
    r = _post(_client(db_url), _event())
    assert (r.status_code, r.json()["status"]) == (202, "accepted")
    assert _stored(engine) == (1, 1)


@pytest.mark.parametrize(
    ("label", "make", "status", "outcome"),
    [
        ("bad signature", lambda c: _post(c, _event(), secret="wrong-secret"), 401,
         "invalid_signature"),
        ("no signature", lambda c: c.post("/webhooks/jsm", content=_event(),
         headers={"x-atlassian-webhook-identifier": "d-1"}), 401, "invalid_signature"),
        ("oversize", lambda c: _post(c, b"x" * (MAX_BODY_BYTES + 1)), 413, "payload_too_large"),
        ("missing delivery id", lambda c: _post(c, _event(), delivery=None), 400,
         "missing_delivery_id"),
        ("malformed delivery id", lambda c: _post(c, _event(), delivery="bad id; drop"), 400,
         "missing_delivery_id"),
        ("malformed json", lambda c: _post(c, b"{not json"), 400, "malformed_event"),
        ("foreign project", lambda c: _post(c, _event("PROD-9")), 202, "ignored"),
        ("stale event", lambda c: _post(c, _event(timestamp=int((time.time() - 3 * 86400) * 1000))),
         202, "ignored"),
        ("ignored type", lambda c: _post(c, json.dumps({"webhookEvent": "jira:worklog_updated",
         "issue": {"key": "CRED-1"}}).encode()), 202, "ignored"),
    ],
)  # fmt: skip
def test_refusals_store_nothing(
    engine: Engine, db_url: str, label: str, make: Any, status: int, outcome: str
) -> None:
    r = make(_client(db_url))
    assert r.status_code == status, label
    assert r.json()["status"] == outcome, label
    assert _stored(engine) == (0, 0), label


def test_no_secret_configured_refuses_everything(engine: Engine, db_url: str) -> None:
    r = _post(_client(db_url, jsm_webhook_secret=""), _event())
    assert (r.status_code, r.json()["status"]) == (503, "webhook_secret_not_configured")
    assert _stored(engine) == (0, 0)


def test_rate_limit_answers_429_and_stores_nothing_extra(engine: Engine, db_url: str) -> None:
    client = _client(db_url, webhook_rate_per_minute=1, webhook_burst=2)
    codes = [_post(client, _event(f"CRED-{i}"), delivery=f"d-{i}").status_code for i in range(5)]
    assert codes[:2] == [202, 202]
    assert set(codes[2:]) == {429}
    assert _stored(engine) == (2, 2)
