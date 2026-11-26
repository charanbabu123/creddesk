"""JSM field bootstrap against a stateful fake Jira (httpx.MockTransport, no network)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from app.agent.schemas import load_schema
from app.integrations.jsm.bootstrap import (
    CF,
    BootstrapError,
    JiraAdmin,
    apply,
    load_field_specs,
    plan,
    write_mapping,
)


class FakeJira:
    """Just enough of the Jira Cloud REST v3 custom-field endpoints, with paging."""

    def __init__(self) -> None:
        self.fields: dict[str, dict[str, Any]] = {}
        self.contexts: dict[str, list[dict[str, Any]]] = {}
        self.options: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.requests: list[httpx.Request] = []
        self.next_id = 10100
        self.deny_create = False

    def _id(self) -> str:
        self.next_id += 1
        return str(self.next_id)

    def _page(self, values: list[dict[str, Any]], request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("startAt", 0))
        size = 3  # small pages to exercise paging
        chunk = values[start : start + size]
        return httpx.Response(200, json={"values": chunk, "isLast": start + size >= len(values)})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/rest/api/3/myself":
            return httpx.Response(
                200, json={"accountId": "creddesk-bot", "displayName": "CredDesk"}
            )
        if path == "/rest/api/3/field/search":
            query = request.url.params["query"].lower()
            hits = [f for f in self.fields.values() if query in f["name"].lower()]
            return self._page(hits, request)
        if path == "/rest/api/3/field" and request.method == "POST":
            if self.deny_create:
                return httpx.Response(403, json={"errorMessages": ["no"]})
            fid = f"customfield_{self._id()}"
            self.fields[fid] = {"id": fid, **body}
            return httpx.Response(201, json={"id": fid, "key": fid})
        parts = path.split("/")
        if path.startswith("/rest/api/3/field/") and parts[-1] == "context":
            fid = parts[5]
            if request.method == "POST":
                ctx = {"id": self._id(), "name": body["name"], "isGlobalContext": True}
                self.contexts.setdefault(fid, []).append(ctx)
                return httpx.Response(201, json=ctx)
            return self._page(self.contexts.get(fid, []), request)
        if path.startswith("/rest/api/3/field/") and parts[-1] == "option":
            key = (parts[5], parts[7])
            if request.method == "POST":
                created = [{"id": self._id(), **o} for o in body["options"]]
                self.options.setdefault(key, []).extend(created)
                return httpx.Response(200, json={"options": created})
            return self._page(self.options.get(key, []), request)
        if path == "/rest/api/3/priority/search":
            names = ["Highest", "High", "Medium", "Low", "Lowest"]
            values = [{"id": str(i + 1), "name": n} for i, n in enumerate(names)]
            return self._page(values, request)
        if path == "/rest/servicedeskapi/servicedesk":
            start = int(request.url.params.get("start", 0))
            desks = [{"id": "3", "projectKey": "OTHER"}, {"id": "7", "projectKey": "CRED"}]
            chunk = desks[start : start + 1]
            return httpx.Response(
                200, json={"values": chunk, "isLastPage": start + 1 >= len(desks)}
            )
        return httpx.Response(404, json={"path": path})

    def admin(self) -> JiraAdmin:
        return JiraAdmin(
            httpx.Client(
                base_url="https://sandbox.example.test", transport=httpx.MockTransport(self.handler)
            )
        )

    def posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]


def test_field_specs_come_from_the_schema() -> None:
    specs = {s.key: s for s in load_field_specs()}
    schema = load_schema()
    for key in ("product_area", "intent", "persona", "component", "root_cause", "resolution_code"):
        assert specs[key].values == tuple(schema.values(key))
    assert specs["customer_tier"].values == tuple(schema.values("customer_tier"))
    assert specs["ai_mode"].values == ("auto", "draft", "escalate")
    assert specs["ai_confidence"].type == "number"
    assert len({s.name.casefold() for s in specs.values()}) == len(specs)


def test_dry_run_reads_but_never_writes() -> None:
    jira = FakeJira()
    actions, _ = plan(load_field_specs(), jira.admin())
    kinds = [a.kind for a in actions]
    assert kinds.count("create_field") == 9
    assert kinds.count("add_options") == 8
    assert jira.posts() == []


def test_apply_creates_everything_and_a_second_run_is_a_noop(tmp_path: Path) -> None:
    jira = FakeJira()
    admin = jira.admin()
    specs = load_field_specs()
    _, states = plan(specs, admin)
    apply(states, admin)
    created = [json.loads(r.content) for r in jira.posts() if r.url.path == "/rest/api/3/field"]
    assert len(created) == 9
    by_name = {c["name"]: c for c in created}
    assert by_name["AI mode"]["type"] == f"{CF}:select"
    assert by_name["AI mode"]["searcherKey"] == f"{CF}:multiselectsearcher"
    assert by_name["AI confidence"]["type"] == f"{CF}:float"
    assert by_name["AI confidence"]["searcherKey"] == f"{CF}:exactnumber"

    mapping_path = tmp_path / "jsm_mapping.yaml"
    write_mapping(states, admin.priorities(), mapping_path)
    mapping = yaml.safe_load(mapping_path.read_text(encoding="utf-8"))
    assert mapping["priority"]["P0"] == {"name": "Highest", "id": "1"}
    assert mapping["priority"]["P3"]["name"] == "Low"
    intent = mapping["fields"]["intent"]
    assert set(intent["options"]) == set(load_schema().values("intent"))
    assert all(intent["options"].values())
    assert intent["jql"] == f"cf[{intent['id'].removeprefix('customfield_')}]"

    posts_before = len(jira.posts())
    actions, states_again = plan(specs, admin)
    assert {a.kind for a in actions} == {"noop"}
    apply(states_again, admin)
    assert len(jira.posts()) == posts_before


def test_only_missing_options_are_added() -> None:
    jira = FakeJira()
    admin = jira.admin()
    ai_mode = [s for s in load_field_specs() if s.key == "ai_mode"]
    _, states = plan(ai_mode, admin)
    apply(states, admin)
    field_id = states[0].field_id
    assert field_id is not None
    # Someone deletes an option by hand; the next run adds just that one back.
    ctx = jira.contexts[field_id][0]["id"]
    jira.options[(field_id, ctx)] = [
        o for o in jira.options[(field_id, ctx)] if o["value"] != "draft"
    ]
    actions, states = plan(ai_mode, admin)
    assert [(a.kind, a.detail) for a in actions] == [("add_options", "draft")]
    apply(states, admin)
    last = json.loads(jira.posts()[-1].content)
    assert last == {"options": [{"value": "draft", "disabled": False}]}


def test_missing_admin_permission_is_explained() -> None:
    jira = FakeJira()
    jira.deny_create = True
    admin = jira.admin()
    _, states = plan(load_field_specs()[:1], admin)
    with pytest.raises(BootstrapError, match="Administer Jira"):
        apply(states, admin)


def test_service_desk_lookup_pages_through_desks() -> None:
    admin = FakeJira().admin()
    assert admin.service_desk_id("cred") == "7"
    assert admin.service_desk_id("NOPE") is None
