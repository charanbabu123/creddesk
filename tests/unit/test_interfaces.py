"""Integration interfaces and their fakes; the Slack webhook client over respx; /health (no DB)."""

from __future__ import annotations

import json
import math

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.integrations.crm.base import CRMAccount, CRMClient, FakeCRMClient
from app.integrations.embeddings.base import Embedder, FakeEmbedder, FastEmbedEmbedder
from app.integrations.jira.base import FakeJiraClient, JiraClient, NewIssue
from app.integrations.jsm.base import FakeJSMClient, JSMClient, JSMIssue
from app.integrations.slack.client import (
    FakeSlackClient,
    NullSlackClient,
    SlackClient,
    SlackError,
    WebhookSlackClient,
)
from app.main import create_app
from tests.conftest import make_settings

WEBHOOK = "https://hooks.example.test/services/T000/B000/XXXX"


def test_fakes_satisfy_their_protocols() -> None:
    assert isinstance(FakeEmbedder(), Embedder)
    assert isinstance(FastEmbedEmbedder(), Embedder)
    assert isinstance(FakeJSMClient(), JSMClient)
    assert isinstance(FakeJiraClient(), JiraClient)
    assert isinstance(FakeCRMClient(), CRMClient)
    assert isinstance(FakeSlackClient(), SlackClient)
    assert isinstance(NullSlackClient(), SlackClient)


def test_fake_embedder_is_deterministic_and_normalized() -> None:
    embedder = FakeEmbedder()
    a, b = embedder.embed_documents(["credentialing status", "credentialing status"])
    assert a == b
    assert len(a) == 1024  # the gateway dimension (ADR-007)
    assert math.isclose(sum(x * x for x in a), 1.0, rel_tol=1e-9)
    assert embedder.embed_query("other") != a


def test_fastembed_loads_lazily() -> None:
    embedder = FastEmbedEmbedder()
    assert embedder.dim == 384
    assert embedder._model is None  # nothing downloaded at construction


def test_fake_jsm_records_writes_in_the_changelog() -> None:
    jsm = FakeJSMClient(account_id="bot-1")
    jsm.add_issue(JSMIssue(key="CD-1", summary="status?", status="Open"))
    jsm.set_fields("CD-1", {"AI mode": "draft"})
    jsm.add_labels("CD-1", ["needs-human-triage"])
    comment_id = jsm.add_comment("CD-1", "draft reply", internal=True)
    assert jsm.get_issue("CD-1").fields == {"AI mode": "draft"}
    assert [c.field for c in jsm.changelog("CD-1")] == ["AI mode", "labels"]
    assert {c.author_account_id for c in jsm.changelog("CD-1")} == {"bot-1"}
    assert jsm.comments["CD-1"][0] == {"id": comment_id, "body": "draft reply", "internal": True}


def test_fake_jira_and_crm() -> None:
    jira = FakeJiraClient()
    ref = jira.create_issue(
        NewIssue(project_key="ENG", summary="x", description="y", labels=["c1"])
    )
    assert ref.key == "ENG-1"
    assert jira.find_by_label("ENG", "c1") == [ref]
    crm = FakeCRMClient([CRMAccount(org="Acme Health", domain="acme.example.com", tier="gold")])
    found = crm.account_for_email("ops@ACME.example.com")
    assert found is not None
    assert found.tier == "gold"
    assert crm.account_for_email("nobody") is None


@respx.mock
def test_slack_webhook_posts_json() -> None:
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200, text="ok"))
    WebhookSlackClient(WEBHOOK, http=httpx.Client()).post("budget reached")
    assert json.loads(route.calls.last.request.content) == {"text": "budget reached"}


@respx.mock
def test_slack_errors_raise_without_the_url() -> None:
    respx.post(WEBHOOK).mock(return_value=httpx.Response(400, text="invalid_payload"))
    with pytest.raises(SlackError) as info:
        WebhookSlackClient(WEBHOOK, http=httpx.Client()).post("x")
    assert "hooks.example.test" not in str(info.value)
    assert "invalid_payload" in str(info.value)


def test_health_reports_db_down_with_503_and_a_trace_id() -> None:
    app = create_app(make_settings(database_url="postgresql+psycopg://u:p@127.0.0.1:1/none"))
    with TestClient(app) as client:
        response = client.get("/health", headers={"X-Trace-Id": "abcdef12-3456"})
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "db": "down"}
    assert response.headers["X-Trace-Id"] == "abcdef12-3456"


def test_invalid_trace_ids_are_replaced() -> None:
    app = create_app(make_settings(database_url="postgresql+psycopg://u:p@127.0.0.1:1/none"))
    with TestClient(app) as client:
        response = client.get("/health", headers={"X-Trace-Id": "bad id!"})
    assert len(response.headers["X-Trace-Id"]) == 32
