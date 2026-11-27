"""Feedback (edit ratio, field agreement), product-intelligence clustering and payloads, the Jira
client (respx) and the MCP queue-window parser. No network, no database."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from app.feedback.agreement import outcomes_from_rows, summarize
from app.feedback.edits import bucket_of, edit_ratio, levenshtein
from app.integrations.jira.base import FakeJiraClient, JiraClient, NewIssue
from app.integrations.jira.client import HttpJiraClient, JiraError, adf
from app.intel.cluster import cluster_key, cluster_texts
from app.intel.run import IntelItem, analyze, build_payloads, load_config, upsert_jira
from app.mcp_server.service import parse_since

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)


def test_levenshtein_and_buckets() -> None:
    assert levenshtein("kitten", "sitting") == 3
    assert edit_ratio("same text", "same   text") == 0.0
    assert bucket_of(0.05) == "accepted"
    assert bucket_of(0.3) == "edited"
    assert bucket_of(0.9) == "rewritten"
    assert edit_ratio("", "") == 0.0
    assert edit_ratio("abc", "xyz") == 1.0


def test_agent_edit_of_ai_field_is_a_disagreement() -> None:
    rows = [
        ("CRED-1", "Request intent", "app_status", "creddesk", T0),
        ("CRED-1", "Request intent", "missing_info", "agent", T0 + timedelta(minutes=5)),
        ("CRED-1", "Product area", "credentialing", "creddesk", T0),
        ("CRED-1", "priority", "High", "creddesk", T0),
        ("CRED-2", "Request intent", "caqh", "creddesk", T0),
        ("CRED-2", "status", "Resolved", "agent", T0),  # not an AI field
    ]
    outcomes = outcomes_from_rows(rows)
    by = {(o.ticket_key, o.field): o for o in outcomes}
    assert by[("CRED-1", "intent")].agrees is False
    assert by[("CRED-1", "intent")].final_set_by == "agent"
    assert by[("CRED-1", "product_area")].agrees is True
    assert by[("CRED-1", "priority")].ai_value == "P1"
    report = summarize(outcomes)
    assert report["by_field"]["intent"]["agreement"] == 0.5
    assert report["by_intent"]["missing_info"]["intent"]["agree"] == 0
    assert report["disagreements"][0]["field"] == "intent"


def _items() -> list[IntelItem]:
    texts = {
        "product_defect": ["upload button fails pdf error"] * 4 + ["webhook api timeout"] * 4,
        "kb_gap": ["caqh attestation question how"] * 5,
    }
    items = []
    n = 0
    for rc, values in texts.items():
        for t in values:
            n += 1
            items.append(
                IntelItem(
                    key=f"SYN-{n:04d}",
                    root_cause=rc,
                    intent="document_upload",
                    tier="enterprise" if n % 2 else "standard",
                    resolved_at=T0 - timedelta(days=n % 40),
                    text=t,
                    example=t[:20],
                    simulated=True,
                )
            )
    return items


def test_clustering_is_deterministic_and_keys_are_stable() -> None:
    texts = ["upload button fails pdf"] * 4 + ["webhook api timeout error"] * 4
    a, noise_a = cluster_texts(texts)
    b, noise_b = cluster_texts(texts)
    assert [g.members for g in a] == [g.members for g in b]
    assert noise_a == noise_b
    assert len(a) == 2
    assert cluster_key("kb_gap", ["b", "a"]) == cluster_key("kb_gap", ["a", "b"])
    small, _ = cluster_texts(["one", "two"], min_tickets_to_cluster=6)
    assert len(small) == 1
    assert small[0].members == [0, 1]


def test_analyze_scores_trends_and_payloads() -> None:
    config = load_config()
    items = _items()
    results, meta = analyze(items, config, as_of=T0)
    assert results, meta
    assert results == sorted(results, key=lambda r: (-r.score, r.cluster_key))
    assert {r.trend for r in results} <= {"new", "rising", "falling", "flat"}
    for r in results:
        assert r.size > 0
        assert r.score > 0
    build_payloads(results, items, config, eng_project="ENG", ops_project="OPS", simulated=True)
    kinds = {r.root_cause: r.payload["kind"] for r in results}
    assert kinds["product_defect"] == "jira_issue"
    assert kinds["kb_gap"] == "kb_outline"
    defect = next(r for r in results if r.root_cause == "product_defect")
    assert "SIMULATED" in defect.payload["issue"]["description"]
    assert defect.severity in {"low", "medium", "high"}

    jira = FakeJiraClient()
    assert isinstance(jira, JiraClient)
    first = upsert_jira(results, jira)
    second = upsert_jira(results, jira)
    assert all(a["action"] == "created" for a in first)
    assert all(a["action"] == "updated" for a in second)
    assert len(jira.created) == len(first)  # the rerun updated instead of duplicating
    assert {a["issue"] for a in first} == {a["issue"] for a in second}


def test_upsert_refuses_unconfigured_projects() -> None:
    config = load_config()
    items = _items()
    results, _ = analyze(items, config, as_of=T0)
    build_payloads(results, items, config, eng_project="", ops_project="", simulated=True)
    with pytest.raises(RuntimeError):
        upsert_jira(results, FakeJiraClient())


@respx.mock
def test_http_jira_client() -> None:
    base = "https://jira.example.test"
    create = respx.post(f"{base}/rest/api/3/issue").mock(
        return_value=httpx.Response(201, json={"key": "ENG-7"})
    )
    search = respx.post(f"{base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json={"issues": [
            {"key": "ENG-7", "fields": {"summary": "s", "status": {"name": "To Do"}}}]})
    )  # fmt: skip
    edit = respx.put(f"{base}/rest/api/3/issue/ENG-7").mock(return_value=httpx.Response(204))
    respx.get(f"{base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "bot-1"})
    )
    client = HttpJiraClient(base, "bot@example.test", "token", allowed_projects=frozenset({"ENG"}),
                            sleep=lambda _s: None, bot_account_id="bot-1")  # fmt: skip
    issue = NewIssue(project_key="ENG", summary="s", description="line 1\nline 2",
                     labels=["creddesk-intel-x", "bad label!"])  # fmt: skip
    assert client.create_issue(issue).key == "ENG-7"
    sent = json.loads(create.calls[0].request.content)["fields"]
    assert sent["labels"] == ["creddesk-intel-x"]
    assert sent["description"]["type"] == "doc"
    assert [r.key for r in client.find_by_label("ENG", "creddesk-intel-x")] == ["ENG-7"]
    assert 'labels = "creddesk-intel-x"' in json.loads(search.calls[0].request.content)["jql"]
    client.update_issue("ENG-7", issue)
    assert edit.called
    with pytest.raises(JiraError):
        client.create_issue(issue.model_copy(update={"project_key": "PROD"}))
    with pytest.raises(JiraError):
        client.find_by_label("ENG", 'x" OR project = PROD')
    assert adf("a\n\nb")["content"][1]["content"][0]["text"] == "b"


def test_parse_since() -> None:
    now = datetime(2026, 11, 27, 13, 5, tzinfo=UTC)
    assert parse_since("today", now) == datetime(2026, 11, 27, tzinfo=UTC)
    assert parse_since("24h", now) == now - timedelta(hours=24)
    assert parse_since("7d", now) == now - timedelta(days=7)
    assert parse_since("2026-11-01T00:00:00", now) == datetime(2026, 11, 1, tzinfo=UTC)
