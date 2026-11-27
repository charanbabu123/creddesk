"""Create CredDesk's JSM custom fields and options (SPEC §10). Dry run by default.

    uv run python -m app.integrations.jsm.bootstrap            # dry run: reads, plans, no writes
    uv run python -m app.integrations.jsm.bootstrap --offline  # plan from config only
    uv run python -m app.integrations.jsm.bootstrap --apply    # writes (only with the owner's OK)
    uv run python -m app.integrations.jsm.bootstrap --lookup-service-desk CRED

Idempotent: fields are found by exact name, contexts and options are only added when missing. With
`--apply` it writes field, context and option ids plus the native priority mapping to
`config/jsm_mapping.yaml`. It authenticates as CredDesk's own Atlassian account
(`JSM_EMAIL`, `JSM_API_TOKEN`); creating fields needs the Administer Jira permission, so the owner
grants that account Jira admin for the run and revokes it afterwards (docs/SETUP_JSM.md).

Endpoints (Jira Cloud REST v3, checked 2026-11-26 against the official API spec):
- Find custom fields: GET /rest/api/3/field/search?type=custom&query= (paged with
  startAt/maxResults/isLast; partial, case-insensitive match, so names are compared exactly here)
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-fields/
- Create a field: POST /rest/api/3/field {name, description, type, searcherKey} (Administer Jira)
  select: ...customfieldtypes:select + ...:multiselectsearcher; number: ...:float + ...:exactnumber
- Contexts: GET/POST /rest/api/3/field/{fieldId}/context (Administer Jira). Whether a new field
  gets a default context is not documented, so we create a global one when none exists.
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-custom-field-contexts/
- Options: GET/POST /rest/api/3/field/{fieldId}/context/{contextId}/option {"options": [...]}
  (at most 1,000 per request)
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-custom-field-options/
- Screens: POST /rest/api/3/screens/{screenId}/tabs/{tabId}/fields {"fieldId"}; a field must be on
  the edit screen before PUT /issue can set it.
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-screens/
- Priorities: GET /rest/api/3/priority/search (paged).
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-priorities/
- Service desks: GET /rest/servicedeskapi/servicedesk (values[].id/projectKey; paged with
  start/limit/isLastPage).
  https://developer.atlassian.com/cloud/jira/service-desk/rest/api-group-servicedesk/
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml

from app.agent.schemas import load_schema

REPO_ROOT = Path(__file__).resolve().parents[3]
FIELDS_PATH = REPO_ROOT / "config" / "jsm_fields.yaml"
MAPPING_PATH = REPO_ROOT / "config" / "jsm_mapping.yaml"
CF = "com.atlassian.jira.plugin.system.customfieldtypes"
FIELD_TYPES: dict[str, tuple[str, str]] = {
    "select": (f"{CF}:select", f"{CF}:multiselectsearcher"),
    "number": (f"{CF}:float", f"{CF}:exactnumber"),
}
DESCRIPTION = "Written by CredDesk AI (portfolio sandbox). Values come from config/schema.yaml."

ActionKind = Literal["create_field", "create_context", "add_options", "add_to_screen", "noop"]


class BootstrapError(RuntimeError):
    pass


@dataclass(frozen=True)
class FieldSpec:
    key: str
    name: str
    type: str
    values: tuple[str, ...]


@dataclass
class Action:
    kind: ActionKind
    field: str
    detail: str


@dataclass
class FieldState:
    spec: FieldSpec
    field_id: str | None = None
    context_id: str | None = None
    options: dict[str, str] = field(default_factory=dict)  # value -> option id


def load_field_specs(path: Path = FIELDS_PATH) -> list[FieldSpec]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema = load_schema()
    specs = []
    for entry in data["custom_fields"]:
        values: tuple[str, ...] = ()
        if entry["type"] == "select":
            source = entry.get("values_from")
            if source:
                values = tuple(schema.values(str(source).removeprefix("schema:")))
            else:
                values = tuple(entry["values"])
        if entry["type"] not in FIELD_TYPES:
            raise BootstrapError(f"unsupported field type {entry['type']!r}")
        specs.append(FieldSpec(entry["key"], entry["name"], entry["type"], values))
    return specs


def native_mapping(path: Path = FIELDS_PATH) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))["native"]
    return data


# ---------------------------------------------------------------------- HTTP


class JiraAdmin:
    def __init__(self, client: httpx.Client) -> None:
        self.http = client

    @classmethod
    def from_settings(cls, base_url: str, email: str, token: str) -> JiraAdmin:
        client = httpx.Client(
            base_url=base_url.rstrip("/"),
            auth=(email, token),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=30.0,
        )
        return cls(client)

    def _check(self, response: httpx.Response, what: str) -> Any:
        if response.status_code in (401, 403):
            raise BootstrapError(
                f"{what}: HTTP {response.status_code}. Creating fields needs the Administer Jira "
                "permission: grant CredDesk's account Jira admin for this run (docs/SETUP_JSM.md)."
            )
        if response.status_code >= 400:
            raise BootstrapError(f"{what}: HTTP {response.status_code}: {response.text[:300]}")
        return response.json() if response.content else {}

    def _paged(self, path: str, params: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
        start = 0
        while True:
            query = {**(params or {}), "startAt": start, "maxResults": 50}
            page = self._check(self.http.get(path, params=query), f"GET {path}")
            values = page.get("values", [])
            yield from values
            if page.get("isLast", True) or not values:
                return
            start += len(values)

    def myself(self) -> dict[str, Any]:
        result: dict[str, Any] = self._check(self.http.get("/rest/api/3/myself"), "GET myself")
        return result

    def find_field(self, name: str) -> str | None:
        for item in self._paged("/rest/api/3/field/search", {"type": "custom", "query": name}):
            if str(item.get("name", "")).casefold() == name.casefold():
                return str(item["id"])
        return None

    def create_field(self, spec: FieldSpec) -> str:
        type_key, searcher = FIELD_TYPES[spec.type]
        body = {
            "name": spec.name,
            "description": DESCRIPTION,
            "type": type_key,
            "searcherKey": searcher,
        }
        created = self._check(self.http.post("/rest/api/3/field", json=body), "create field")
        return str(created["id"])

    def contexts(self, field_id: str) -> list[dict[str, Any]]:
        return list(self._paged(f"/rest/api/3/field/{field_id}/context"))

    def create_global_context(self, field_id: str) -> str:
        body = {"name": "CredDesk (global)", "description": DESCRIPTION, "projectIds": [],
                "issueTypeIds": []}  # fmt: skip
        created = self._check(
            self.http.post(f"/rest/api/3/field/{field_id}/context", json=body), "create context"
        )
        return str(created["id"])

    def options(self, field_id: str, context_id: str) -> dict[str, str]:
        path = f"/rest/api/3/field/{field_id}/context/{context_id}/option"
        return {str(o["value"]): str(o["id"]) for o in self._paged(path)}

    def add_options(self, field_id: str, context_id: str, values: list[str]) -> dict[str, str]:
        path = f"/rest/api/3/field/{field_id}/context/{context_id}/option"
        body = {"options": [{"value": v, "disabled": False} for v in values]}
        created = self._check(self.http.post(path, json=body), "add options")
        return {str(o["value"]): str(o["id"]) for o in created.get("options", [])}

    def add_to_screen(self, screen_id: str, field_id: str) -> None:
        tabs = self._check(self.http.get(f"/rest/api/3/screens/{screen_id}/tabs"), "screen tabs")
        if not tabs:
            raise BootstrapError(f"screen {screen_id} has no tabs")
        tab_id = tabs[0]["id"]
        path = f"/rest/api/3/screens/{screen_id}/tabs/{tab_id}/fields"
        response = self.http.post(path, json={"fieldId": field_id})
        if response.status_code == 400 and "already" in response.text.lower():
            return
        self._check(response, f"add {field_id} to screen {screen_id}")

    def priorities(self) -> dict[str, str]:
        return {str(p["name"]): str(p["id"]) for p in self._paged("/rest/api/3/priority/search")}

    def service_desk_id(self, project_key: str) -> str | None:
        start = 0
        while True:
            page = self._check(
                self.http.get(
                    "/rest/servicedeskapi/servicedesk", params={"start": start, "limit": 50}
                ),
                "GET servicedesk",
            )
            for desk in page.get("values", []):
                if str(desk.get("projectKey", "")).upper() == project_key.upper():
                    return str(desk["id"])
            if page.get("isLastPage", True):
                return None
            start += len(page.get("values", []))


# ---------------------------------------------------------------------- plan and apply


def plan(specs: list[FieldSpec], admin: JiraAdmin | None) -> tuple[list[Action], list[FieldState]]:
    """Read the current state (when connected) and list what `--apply` would do."""
    actions: list[Action] = []
    states: list[FieldState] = []
    for spec in specs:
        state = FieldState(spec)
        if admin is not None:
            state.field_id = admin.find_field(spec.name)
        if state.field_id is None:
            actions.append(Action("create_field", spec.name, f"{spec.type} field"))
        elif admin is not None:
            contexts = admin.contexts(state.field_id)
            if contexts:
                state.context_id = str(contexts[0]["id"])
                if spec.type == "select":
                    state.options = admin.options(state.field_id, state.context_id)
        if spec.type == "select":
            if state.context_id is None:
                actions.append(Action("create_context", spec.name, "global context"))
            missing = [v for v in spec.values if v not in state.options]
            if missing:
                actions.append(Action("add_options", spec.name, ", ".join(missing)))
        if not any(a.field == spec.name for a in actions):
            actions.append(Action("noop", spec.name, f"exists ({state.field_id})"))
        states.append(state)
    return actions, states


def apply(
    states: list[FieldState], admin: JiraAdmin, screen_ids: list[str] | None = None
) -> list[str]:
    log: list[str] = []
    for state in states:
        spec = state.spec
        if state.field_id is None:
            state.field_id = admin.create_field(spec)
            log.append(f"created field {spec.name} -> {state.field_id}")
        if spec.type == "select":
            if state.context_id is None:
                existing = admin.contexts(state.field_id)
                state.context_id = (
                    str(existing[0]["id"])
                    if existing
                    else admin.create_global_context(state.field_id)
                )
                log.append(f"context for {spec.name}: {state.context_id}")
            missing = [v for v in spec.values if v not in state.options]
            if missing:
                state.options.update(admin.add_options(state.field_id, state.context_id, missing))
                log.append(f"added {len(missing)} option(s) to {spec.name}")
        for screen_id in screen_ids or []:
            admin.add_to_screen(screen_id, state.field_id)
            log.append(f"{spec.name} on screen {screen_id}")
    return log


def write_mapping(
    states: list[FieldState], priorities: dict[str, str], path: Path = MAPPING_PATH
) -> None:
    native = native_mapping()
    mapping = {
        "generated_by": "python -m app.integrations.jsm.bootstrap --apply",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "fields": {
            s.spec.key: {
                "name": s.spec.name,
                "id": s.field_id,
                "jql": f"cf[{(s.field_id or '').removeprefix('customfield_')}]",
                "context_id": s.context_id,
                "options": {v: s.options.get(v) for v in s.spec.values},
            }
            for s in states
        },
        "priority": {
            level: {"name": name, "id": priorities.get(name)}
            for level, name in native["priority"].items()
        },
        "labels": native["labels"],
    }
    path.write_text(yaml.safe_dump(mapping, sort_keys=False), encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    from app.core.settings import get_settings

    parser = argparse.ArgumentParser(description="Create CredDesk's JSM custom fields (SPEC §10)")
    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument("--apply", action="store_true", help="write to JSM (owner's OK only)")
    run_mode.add_argument(
        "--dry-run", action="store_true", help="read-only plan (the default; explicit form)"
    )
    parser.add_argument("--offline", action="store_true", help="plan from config, no network")
    parser.add_argument("--screen-ids", default="", help="comma-separated screens to add fields to")
    parser.add_argument("--lookup-service-desk", metavar="PROJECT_KEY", default=None)
    args = parser.parse_args(argv)

    settings = get_settings()
    specs = load_field_specs()
    token = settings.jsm_api_token.get_secret_value()
    connected = bool(settings.jsm_base_url and settings.jsm_email and token) and not args.offline
    if (args.apply or args.lookup_service_desk) and not connected:
        print("JSM_BASE_URL, JSM_EMAIL and JSM_API_TOKEN are needed (and not --offline)",
              file=sys.stderr)  # fmt: skip
        return 2
    admin = (
        JiraAdmin.from_settings(settings.jsm_base_url, settings.jsm_email, token)
        if connected
        else None
    )
    try:
        if args.lookup_service_desk and admin is not None:
            desk = admin.service_desk_id(args.lookup_service_desk)
            print(f"JSM_SERVICE_DESK_ID={desk}" if desk else "no service desk with that key")
            return 0 if desk else 1
        if admin is not None:
            me = admin.myself()
            print(f"connected as account {me.get('accountId')} ({me.get('displayName')})")
        actions, states = plan(specs, admin)
        mode = "APPLY" if args.apply else "DRY RUN" + ("" if connected else " (offline)")
        print(f"--- {mode}: {len(specs)} custom fields ---")
        for action in actions:
            print(f"  {action.kind:<15} {action.field:<20} {action.detail}")
        if not args.apply:
            print("no changes made. Re-run with --apply only after the owner's OK.")
            return 0
        assert admin is not None  # noqa: S101 - guarded by `connected` above
        screens = [s.strip() for s in args.screen_ids.split(",") if s.strip()]
        for line in apply(states, admin, screens):
            print(f"  {line}")
        write_mapping(states, admin.priorities())
        print(f"wrote {MAPPING_PATH.relative_to(REPO_ROOT)}")
        return 0
    except BootstrapError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
