"""Changelog sync, simulated history loading, the SLA monitor, field agreement through the sync,
product intelligence persistence and the feedback curation queue."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, insert, select

from app.analytics import sla_monitor
from app.analytics.metrics import support_report
from app.analytics.sync import load_simulated, sync_live
from app.core.alerts import Alerter
from app.db import models as m
from app.feedback.agreement import field_agreement
from app.feedback.curate import decide, pending
from app.feedback.edits import record_final_reply
from app.integrations.jira.base import FakeJiraClient
from app.integrations.jsm.base import ChangelogItem, FakeJSMClient, SLAState
from app.integrations.slack.client import FakeSlackClient
from app.intel.run import IntelItem, analyze, build_payloads, load_config, store, upsert_jira
from app.queue.queue import Job
from tests.conftest import make_settings
from tests.db.track2_helpers import NOW

SELF = "creddesk-bot"


class FakeSource:
    def __init__(self, issues: list[dict[str, Any]], logs: dict[str, list[ChangelogItem]],
                 slas: dict[str, list[SLAState]] | None = None) -> None:  # fmt: skip
        self.issues, self.logs, self.slas = issues, logs, slas or {}
        self.since: list[Any] = []

    def myself_account_id(self) -> str:
        return SELF

    def search_updated(self, since: Any, fields: list[str]) -> Iterator[dict[str, Any]]:
        self.since.append(since)
        yield from self.issues

    def changelog(self, key: str) -> list[ChangelogItem]:
        return self.logs.get(key, [])

    def sla_states(self, key: str) -> list[SLAState]:
        return self.slas.get(key, [])


def _item(hid: str, field: str, to: str, author: str, minutes: int,
          kind: str = "atlassian", frm: str | None = None) -> ChangelogItem:  # fmt: skip
    return ChangelogItem(history_id=hid, field=field, from_value=frm, to_value=to,
                         author_account_id=author, author_account_type=kind,
                         at=NOW + timedelta(minutes=minutes))  # fmt: skip


def test_sync_live_classifies_authors_and_records_final_values(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(insert(m.Ticket).values(key="CRED-1", source="jsm"))
        conn.execute(
            insert(m.TicketField),
            [{"ticket_key": "CRED-1", "field": "intent", "ai_value": "app_status"},
             {"ticket_key": "CRED-1", "field": "priority", "ai_value": "P2"}],
        )  # fmt: skip
    issue = {"key": "CRED-1", "fields": {
        "created": "2026-11-20T10:00:00.000-0500", "updated": "2026-11-20T11:00:00.000-0500",
        "status": {"name": "In progress"}, "priority": {"name": "Medium"},
        "reporter": {"accountId": "cust-1"}, "assignee": {"displayName": "Avery"}}}  # fmt: skip
    logs = {"CRED-1": [
        _item("1", "status", "Open", "cust-1", 0, kind="customer"),
        _item("2", "Request intent", "app_status", SELF, 1),
        _item("3", "Request intent", "missing_info", "agent-7", 20, frm="app_status"),
        _item("4", "status", "In progress", "", 25, kind="app"),
    ]}  # fmt: skip
    slas = {"CRED-1": [SLAState(metric="Time to first response", breached=False,
                                remaining_ms=60000, goal_ms=3600000)]}  # fmt: skip
    source = FakeSource([issue], logs, slas)
    report = sync_live(engine, source)
    assert (report.issues, report.changelog_rows, report.errors) == (1, 4, [])
    with engine.connect() as conn:
        authors = dict(conn.execute(select(m.JiraChangelog.history_id,
                                           m.JiraChangelog.author_type)).all())  # fmt: skip
        field = conn.execute(
            select(m.TicketField.final_value, m.TicketField.final_set_by).where(
                m.TicketField.ticket_key == "CRED-1", m.TicketField.field == "intent")
        ).one()  # fmt: skip
        snap = conn.execute(select(m.JiraIssueSnapshot.priority,
                                   m.JiraIssueSnapshot.sla_first_response)).one()  # fmt: skip
        cursor = conn.execute(select(m.SyncState.cursor)).scalar_one()
    assert authors == {"1": "customer", "2": "creddesk", "3": "agent", "4": "automation"}
    assert tuple(field) == ("missing_info", "agent")
    assert snap[0] == "P2"
    assert snap[1]["remaining_ms"] == 60000
    assert cursor.startswith("2026-11-20T11:00")
    # Incremental: the second run starts from the cursor and inserts nothing new.
    again = sync_live(engine, source)
    assert again.changelog_rows == 0
    assert source.since[-1] is not None
    # The agent's edit of an AI-set field is a disagreement in field agreement.
    live = field_agreement(engine, simulated=False)
    assert live["by_field"]["intent"]["agreement"] == 0.0
    assert live["data_label"] == "measured"


def test_load_simulated_is_idempotent_and_kept_apart(engine: Engine, tmp_path: Path) -> None:
    events = [
        {"ticket_key": "SYN-1", "history_id": "SYN-1-001", "field": "status", "from_value": None,
         "to_value": "Open", "author_type": "customer", "at": "2026-11-02T10:00:00-05:00"},
        {"ticket_key": "SYN-1", "history_id": "SYN-1-002", "field": "AI mode", "from_value": None,
         "to_value": "auto", "author_type": "creddesk", "at": "2026-11-02T10:01:00-05:00"},
        {"ticket_key": "SYN-1", "history_id": "SYN-1-003", "field": "comment.public",
         "from_value": None, "to_value": "reply", "author_type": "creddesk",
         "at": "2026-11-02T10:02:00-05:00"},
        {"ticket_key": "SYN-1", "history_id": "SYN-1-004", "field": "status",
         "from_value": "Open", "to_value": "Resolved", "author_type": "agent",
         "at": "2026-11-02T11:00:00-05:00"},
    ]  # fmt: skip
    snaps = [{"ticket_key": "SYN-1", "created_at": "2026-11-02T10:00:00-05:00",
              "resolved_at": "2026-11-02T16:00:00Z", "status": "Resolved", "priority": "P3",
              "queue": "Provider Support", "assignee": "Avery", "mode": "auto",
              "intent": "caqh", "reopen_count": 0, "simulated": True}]  # fmt: skip
    (tmp_path / "changelog.jsonl").write_text("\n".join(json.dumps(e) for e in events), "utf-8")
    (tmp_path / "snapshots.jsonl").write_text(json.dumps(snaps[0]), "utf-8")
    assert load_simulated(engine, tmp_path).changelog_rows == 4
    assert load_simulated(engine, tmp_path).changelog_rows == 0
    report = support_report(engine)
    assert report["live"]["overall"]["tickets"] == 0
    assert report["simulated"]["data_label"] == "simulated"
    assert report["simulated"]["by_mode"]["auto"]["tickets"] == 1
    assert report["simulated"]["overall"]["resolution_attainment"]["value"] == 1.0


def test_sla_monitor_alerts_exactly_once(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(insert(m.Ticket),
                     [{"key": "CRED-5", "source": "jsm", "jsm_status": "In progress"},
                      {"key": "CRED-6", "source": "jsm", "jsm_status": "Resolved"},
                      {"key": "OTHER-1", "source": "jsm", "jsm_status": "Open"}])  # fmt: skip
    jsm = FakeJSMClient(SELF)
    jsm.slas["CRED-5"] = [
        SLAState(metric="Time to resolution", breached=True, remaining_ms=-1, goal_ms=1),
        SLAState(metric="Time to first response", breached=False, remaining_ms=600000,
                 goal_ms=3600000),
        SLAState(metric="Paused one", breached=False, remaining_ms=1, goal_ms=1, paused=True),
    ]  # fmt: skip
    jsm.slas["CRED-6"] = [SLAState(metric="x", breached=True, remaining_ms=0, goal_ms=1)]
    slack = FakeSlackClient()
    for _ in range(3):
        sla_monitor.check_slas(engine, jsm, Alerter(slack, engine), project_key="CRED",
                               warn_minutes=30)  # fmt: skip
    texts = [msg["text"] for msg in slack.messages]
    assert len(texts) == 2
    assert any("breached on CRED-5" in t for t in texts)
    assert any("at risk on CRED-5" in t for t in texts)

    settings = make_settings(sla_monitor_interval_s=60)
    sla_monitor.set_deps_factory(lambda: (engine, jsm, Alerter(slack, engine), settings))
    try:
        sla_monitor.handle_sla_monitor(Job(1, "sla_monitor", {}, 1, 5, "k"))
    finally:
        sla_monitor.set_deps_factory(None)
    assert len(slack.messages) == 2
    with engine.connect() as conn:
        kinds = conn.execute(select(m.Job.kind)).scalars().all()
    assert kinds == ["sla_monitor"]


def test_intel_rerun_updates_rows_and_issues(engine: Engine) -> None:
    config = load_config()
    items = [
        IntelItem(key=f"SYN-{i}", root_cause="product_defect", intent="document_upload",
                  tier="enterprise", resolved_at=NOW - timedelta(days=i), text="upload fails pdf",
                  example="upload fails", simulated=True)
        for i in range(1, 9)
    ]  # fmt: skip
    jira = FakeJiraClient()
    for _ in range(2):
        results, meta = analyze(items, config, as_of=NOW)
        build_payloads(results, items, config, eng_project="ENG", ops_project="OPS",
                       simulated=True)  # fmt: skip
        upsert_jira(results, jira)
        store(engine, results, meta["period"], simulated=True)
    with engine.connect() as conn:
        rows = conn.execute(select(m.IntelCluster.cluster_key, m.IntelCluster.jira_issue_key)).all()
    assert len(rows) == len(results) == 1
    assert rows[0][1] == "ENG-1"
    assert len(jira.created) == 1
    assert len(jira.updated) == 1


def test_feedback_curation(engine: Engine, tmp_path: Path) -> None:
    with engine.begin() as conn:
        draft_id = conn.execute(
            insert(m.Draft).values(ticket_key="CRED-9", mode="draft",
                                   body="Your application is in verification.")
            .returning(m.Draft.id)
        ).scalar_one()  # fmt: skip
    fid = record_final_reply(engine, "CRED-9", "Your application is in verification now. SSN "
                             "123-45-6789")  # fmt: skip
    bad = record_final_reply(engine, "CRED-9", "totally different", label="ai-draft-bad")
    with engine.connect() as conn:
        row = conn.execute(
            select(m.Feedback.final_body_redacted, m.Feedback.bucket, m.Feedback.draft_id).where(
                m.Feedback.id == fid
            )
        ).one()
    assert "123-45-6789" not in row[0]
    assert row[1] in ("accepted", "edited")
    assert row[2] == draft_id
    assert {p["id"] for p in pending(engine)} == {fid, bad}
    curated, fewshot = tmp_path / "curated.jsonl", tmp_path / "fewshot.jsonl"
    assert decide(engine, fid, True, curated_path=curated, fewshot_path=fewshot)["status"] == (
        "approved")  # fmt: skip
    decide(engine, bad, True, curated_path=curated, fewshot_path=fewshot)
    assert len(curated.read_text("utf-8").splitlines()) == 2
    assert len(fewshot.read_text("utf-8").splitlines()) == 1  # ai-draft-bad never becomes a shot
    assert "123-45-6789" not in curated.read_text("utf-8")
    with engine.connect() as conn:
        statuses = conn.execute(select(func.count()).select_from(m.Feedback).where(
            m.Feedback.curation_status == "approved")).scalar_one()  # fmt: skip
    assert statuses == 2
