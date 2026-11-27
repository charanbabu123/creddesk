"""Shared fixtures for agent, tool and widget DB tests: a tiny synthetic world, a two-document KB
(keyword retrieval only), and a scripted fake LLM that answers triage, RAG and resolution calls."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, insert

from app.agent.deps import AgentDeps
from app.agent.keyword_triage import KeywordTriage
from app.agent.service import pii_mask
from app.core.alerts import Alerter
from app.db import models as m
from app.integrations.embeddings.base import FakeEmbedder
from app.integrations.jsm.base import FakeJSMClient
from app.integrations.jsm.writer import JSMWriter
from app.integrations.llm.fake import FakeProvider, reply
from app.integrations.llm.provider import ChatRequest, ChatResponse
from app.integrations.slack.client import FakeSlackClient
from app.kb.answer import RagService
from app.kb.chunker import ChunkParams
from app.kb.indexer import Indexer
from app.kb.ingest import ingest_markdown
from app.kb.retriever import Retriever
from app.kb.sources import MarkdownConfig, SourceConfig, SourcesFile, sync_sources
from app.tracing.postgres import PostgresTracer
from tests.conftest import make_settings
from tests.unit.llm_helpers import BIG_BUDGET, harness

ANA = "ana.lopez@example.com"
BEN = "ben.carter@example.com"
OFFICE = "office@clinic.example.com"
STRANGER = "someone@elsewhere.example.com"
ENTERPRISE = "ops@bigclient.example.com"
NOW = datetime(2026, 11, 20, tzinfo=UTC)


def seed_world(engine: Engine) -> None:
    people = [
        (1, "1111111111", "Ana", "Lopez", ANA),
        (2, "1222222222", "Ben", "Carter", BEN),
        (3, "1333333333", "Cara", "Diaz", "cara.diaz@example.com"),
        (4, "1444444444", "Dan", "Evans", "dan.evans@example.com"),
        (5, "1555555555", "Eve", "Fox", "eve.fox@example.com"),
        (6, "1666666666", "Finn", "Gray", "finn.gray@example.com"),
    ]
    with engine.begin() as conn:
        conn.execute(
            insert(m.Practitioner),
            [
                {
                    "id": i,
                    "npi": n,
                    "first_name": f,
                    "last_name": last,
                    "email": e,
                    "specialty": "family medicine",
                    "state": "OR",
                }
                for i, n, f, last, e in people
            ],
        )
        conn.execute(
            insert(m.ProviderAdmin),
            [
                {"id": 1, "email": OFFICE, "name": "Olivia Office", "org": "Clinic Partners"},
                {"id": 2, "email": "admin2@other.example.com", "name": "Al Two", "org": "Other"},
            ],
        )
        conn.execute(
            insert(m.AdminLink),
            [
                {"admin_id": 1, "practitioner_id": 1},
                {"admin_id": 1, "practitioner_id": 2},
                {"admin_id": 2, "practitioner_id": 3},
            ],
        )
        conn.execute(
            insert(m.Application),
            [
                {
                    "id": "APP-1001",
                    "practitioner_id": 1,
                    "status": "in_verification",
                    "created_at": NOW,
                    "status_changed_at": NOW,
                },
                {
                    "id": "APP-1002",
                    "practitioner_id": 2,
                    "status": "missing_information",
                    "created_at": NOW,
                    "status_changed_at": NOW,
                },
                {
                    "id": "APP-1003",
                    "practitioner_id": 3,
                    "status": "submitted",
                    "created_at": NOW,
                    "status_changed_at": NOW,
                },
            ],
        )
        conn.execute(
            insert(m.ApplicationPlan),
            [
                {
                    "application_id": "APP-1001",
                    "plan_name": "Tailspin Commercial",
                    "status": "pending",
                    "effective_date": None,
                },
                {
                    "application_id": "APP-1001",
                    "plan_name": "Contoso Health",
                    "status": "effective",
                    "effective_date": date(2026, 10, 1),
                },
            ],
        )
        conn.execute(
            insert(m.MissingItem),
            [
                {
                    "id": 1,
                    "application_id": "APP-1002",
                    "item_type": "malpractice_certificate",
                    "description": "Current certificate of insurance with coverage dates",
                    "requested_at": NOW,
                    "resolved_at": None,
                    "kb_url": "kb_authored/malpractice_coi.md",
                },
            ],
        )
        conn.execute(
            insert(m.CrmAccount),
            [
                {
                    "id": 1,
                    "org": "Big Client",
                    "domain": "bigclient.example.com",
                    "tier": "enterprise",
                    "sla_hours": 4,
                    "account_owner": "Pat",
                },
                {
                    "id": 2,
                    "org": "Clinic Partners",
                    "domain": "clinic.example.com",
                    "tier": "mid_market",
                    "sla_hours": 8,
                    "account_owner": "Sam",
                },
            ],
        )


def _source(source_id: str, folder: str, internal: bool) -> SourceConfig:
    return SourceConfig(
        id=source_id,
        name=source_id,
        source_type="internal_markdown" if internal else "authored_markdown",
        location=f"{folder}/",
        owner="tests",
        audience="internal" if internal else "external",
        sensitivity="internal" if internal else "public",
        approval_status="approved",
        trust_level="internal_authored" if internal else "synthetic",
        version=1,
        markdown=MarkdownConfig(path=folder),
    )


KB_DOCS = {
    ("ext", "portal_invitations.md"): (
        "Portal invitations",
        "Invitation links expire after 14 days. Ask your office administrator to send a new "
        "invitation from the portal settings page.",
    ),
    ("int", "escalations.md"): (
        "Escalation policy",
        "Internal only: escalate legal threats to the escalations queue right away.",
    ),
}


def seed_kb(engine: Engine, tmp_path: Path) -> None:
    ext, internal = _source("ext", "ext", False), _source("int", "int", True)
    sync_sources(engine, SourcesFile(version=1, sources=[ext, internal]))
    for (folder, name), (title, body) in KB_DOCS.items():
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / name).write_text(
            f"---\ntitle: {title}\n---\n\n# {title}\n\n{body}\n", "utf-8"
        )
    for src in (ext, internal):
        ingest_markdown(engine, src, root=tmp_path, data_dir=tmp_path / "data")
    Indexer(engine, FakeEmbedder(), ChunkParams(200, 0.0)).run()


def triage_json(
    intent: str,
    *,
    product_area: str = "portal",
    persona: str = "practitioner",
    component: str = "sign_in",
    request_type: str = "portal_access",
    sentiment: str = "neutral",
    confidence: float = 0.95,
    secondary: list[str] | None = None,
    facts: dict[str, Any] | None = None,
    refs: dict[str, Any] | None = None,
    injection: bool = False,
) -> dict[str, Any]:
    return {
        "intent": intent,
        "intent_confidence": confidence,
        "secondary_intents": secondary or [],
        "product_area": product_area,
        "product_area_confidence": confidence,
        "persona": persona,
        "persona_confidence": confidence,
        "component": component,
        "component_confidence": confidence,
        "request_type": request_type,
        "request_type_confidence": confidence,
        "sentiment": sentiment,
        "priority_facts": {"issue_kind": "question", **(facts or {})},
        "referenced_ids": refs or {},
        "injection_suspected": injection,
        "summary": f"Requester asks about {intent.replace('_', ' ')}.",
    }


_KB_BLOCK = re.compile(r'<kb_document [^>]*id="(kb:[^"]+)"[^>]*>\s*(.*?)\s*</kb_document>', re.S)


@dataclass
class Script:
    """What the fake LLM answers; tests change `triage` before each run."""

    triage: dict[str, Any] = field(default_factory=lambda: triage_json("portal_access"))
    resolution: dict[str, Any] = field(
        default_factory=lambda: {
            "root_cause": "kb_gap",
            "resolution_code": "answered_from_kb",
            "rationale": "A findable article would have answered it.",
        }
    )
    seen_user_text: list[str] = field(default_factory=list)

    def __call__(self, request: ChatRequest) -> ChatResponse:
        system = str(request.messages[0]["content"])
        user = "\n".join(str(msg.get("content")) for msg in request.messages[1:])
        self.seen_user_text.append(user)
        if "classify support tickets" in system:
            return reply(json.dumps(self.triage))
        if "Suggest its root cause" in system:
            return reply(json.dumps(self.resolution))
        if "knowledge-base excerpts" in system:
            match = _KB_BLOCK.search(user)
            if match is None:
                return reply(json.dumps({"answer": [], "abstain": True, "abstain_reason": "none"}))
            body = [ln for ln in match.group(2).splitlines() if ln and not ln.startswith("#")]
            sentence = re.split(r"(?<=\.)\s", " ".join(body))[0]
            answer = {"answer": [{"text": sentence, "citations": [match.group(1)]}]}
            return reply(json.dumps(answer))
        return reply(json.dumps({"action": "final", "args": {"text": "done"}}))


@dataclass
class Rig:
    deps: AgentDeps
    jsm: FakeJSMClient
    slack: FakeSlackClient
    script: Script
    provider: FakeProvider


def make_rig(
    engine: Engine, db_url: str, *, act: bool = True, source: str = "live", **settings: Any
) -> Rig:
    script = Script()
    h = harness(default=script, database_url=db_url, **settings)
    jsm = FakeJSMClient()
    slack = FakeSlackClient()
    retriever = Retriever(engine, None, vector_enabled=False)
    deps = AgentDeps(
        settings=make_settings(database_url=db_url, **settings),
        engine=engine,
        tracer=PostgresTracer(engine, mask=pii_mask),
        keyword=KeywordTriage(train_path=Path("does-not-exist.jsonl")),
        budget=lambda: BIG_BUDGET,
        source=source,  # type: ignore[arg-type]
        llm=h.client,
        retriever=retriever,
        rag=RagService(retriever, h.client),
        jsm=jsm,
        writer=JSMWriter(engine, jsm) if act else None,
        alerter=Alerter(slack, engine) if act else None,
        act_enabled=act,
        persist=act,
    )
    return Rig(deps, jsm, slack, script, h.provider)
