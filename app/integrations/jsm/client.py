"""The real Jira Service Management / Jira Cloud client (Phase 3), behind the `JSMClient` protocol.

Authentication is basic auth with CredDesk's *own* Atlassian account (email + API token), never
the owner's (CLAUDE.md rule 5). Enforced in code: every write first checks that `/myself` is
`JSM_BOT_ACCOUNT_ID`; with it unset or different, writes raise `JSMIdentityError` and reads still
work (so read-only checks can run with any token).
- Every issue key is validated and must belong to the sandbox project (`JSM_PROJECT_KEY`) before
  any URL is built.
- Field writes take CredDesk's field names and map them to Jira ids and option ids through
  `config/jsm_mapping.yaml` (written by the bootstrap). With no mapping, writes are refused.
- Retries: 429 and 5xx with jitter, honouring `Retry-After`; at most 4 attempts; a circuit
  breaker stops calls after repeated failures. 4xx errors are final.
- Errors carry the method, path and status, never the response body or credentials.

Endpoints (Atlassian REST docs, checked 2026-11-27):
- GET /rest/api/3/myself; GET and PUT /rest/api/3/issue/{key};
  GET and POST /rest/api/3/issue/{key}/transitions; GET /rest/api/3/issue/{key}/changelog;
  POST /rest/api/3/search/jql
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/
- POST /rest/servicedeskapi/request/{key}/comment ({"body": text, "public": bool});
  GET /rest/servicedeskapi/request/{key}/sla; POST /rest/servicedeskapi/request
  https://developer.atlassian.com/cloud/jira/service-desk/rest/
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from app.core.backoff import full_jitter
from app.core.settings import Settings
from app.integrations.jsm.base import ChangelogItem, JSMIssue, SLAState
from app.integrations.llm.breaker import CircuitBreaker

log = logging.getLogger(__name__)

MAPPING_PATH = Path(__file__).resolve().parents[3] / "config" / "jsm_mapping.yaml"
_ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d{1,9}$")
_RETRYABLE = frozenset({429, 500, 502, 503, 504})
# Requests that are safe to send twice: reads, and CredDesk's PUTs (set field values, add labels).
_REPEATABLE = frozenset({"GET", "PUT"})


class JSMError(RuntimeError):
    def __init__(self, kind: str, message: str, *, status: int | None = None) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.kind in {"rate_limit", "server", "timeout", "connection", "connection_lost"}

    @property
    def outcome_unknown(self) -> bool:
        """The request may have been applied: it was sent, but no definite answer came back.
        A refused connection ("connection") or a 4xx/429 never reached a write."""
        return self.kind in {"server", "timeout", "connection_lost"}


class JSMConfigError(RuntimeError):
    """The client can't safely perform this call (no mapping, wrong project, bad key)."""


class JSMIdentityError(JSMConfigError):
    """A write was refused because the token isn't CredDesk's own Atlassian account (rule 5)."""


def check_write_identity(expected_account_id: str, actual_account_id: str) -> None:
    """Writes go through CredDesk's dedicated account only (CLAUDE.md rule 5).

    The human-wins rule, the webhook loop guard and field agreement all tell CredDesk's changes
    from people's by the changelog author, so a write made with a person's token would be
    indistinguishable from that person's own edit. Reads are allowed with any token.
    """
    if not expected_account_id:
        raise JSMIdentityError(
            "JSM writes are disabled: JSM_BOT_ACCOUNT_ID is not set (CredDesk's own account id)"
        )
    if actual_account_id != expected_account_id:
        raise JSMIdentityError(
            "JSM writes are disabled: the API token does not belong to JSM_BOT_ACCOUNT_ID"
        )


def _kind(status: int) -> str:
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "not_found"
    if status == 409:
        return "conflict"
    if status == 429:
        return "rate_limit"
    if status >= 500:
        return "server"
    return "bad_request"


class FieldMapping:
    """CredDesk field name -> Jira custom field id and allowed option ids."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.fields: dict[str, dict[str, Any]] = data.get("fields") or {}
        self.priority: dict[str, dict[str, Any]] = data.get("priority") or {}

    @classmethod
    def load(cls, path: Path = MAPPING_PATH) -> FieldMapping | None:
        if not path.exists():
            return None
        return cls(yaml.safe_load(path.read_text(encoding="utf-8")) or {})

    def to_jira(self, name: str, value: Any) -> tuple[str, Any]:
        if name == "priority":
            entry = self.priority.get(str(value))
            if not entry or not entry.get("name"):
                raise JSMConfigError(f"no Jira priority mapped for {value!r}")
            return "priority", {"name": entry["name"]}
        spec = self.fields.get(name)
        if not spec or not spec.get("id"):
            raise JSMConfigError(f"field {name!r} has no Jira id in config/jsm_mapping.yaml")
        options = spec.get("options") or {}
        if options:  # select list: an allowed option, sent by id
            option_id = options.get(str(value))
            if option_id is None:
                raise JSMConfigError(f"{value!r} is not an allowed option for {name!r}")
            return str(spec["id"]), {"id": str(option_id)}
        return str(spec["id"]), value

    def from_jira(self, jira_field: str) -> str | None:
        for name, spec in self.fields.items():
            if spec.get("name") == jira_field or spec.get("id") == jira_field:
                return name
        return None


class HttpJSMClient:
    def __init__(
        self,
        base_url: str,
        email: str,
        api_token: str,
        *,
        project_key: str,
        mapping: FieldMapping | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 15.0,
        max_attempts: int = 4,
        sleep: Callable[[float], None] = time.sleep,
        breaker: CircuitBreaker | None = None,
        bot_account_id: str = "",
    ) -> None:
        if not base_url.startswith("https://"):
            raise JSMConfigError("JSM_BASE_URL must be an https URL")
        self.project_key = project_key
        self.bot_account_id = bot_account_id
        self.mapping = mapping
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._breaker = breaker or CircuitBreaker()
        self._account_id: str | None = None
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            auth=(email, api_token),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=timeout_s,
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> HttpJSMClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ plumbing

    def _key(self, key: str) -> str:
        if not _ISSUE_KEY.match(key):
            raise JSMConfigError("malformed issue key")
        if key.split("-", 1)[0] != self.project_key:
            raise JSMConfigError(f"issue {key} is outside the sandbox project {self.project_key}")
        return key

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        attempt = 0
        while True:
            attempt += 1
            self._breaker.before_call()
            try:
                response = self._http.request(method, path, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # never connected: the request certainly wasn't applied
                error = JSMError("connection", f"{method} {path}: {type(exc).__name__}")
            except httpx.TimeoutException:
                error = JSMError("timeout", f"{method} {path} timed out")
            except httpx.HTTPError as exc:
                error = JSMError("connection_lost", f"{method} {path}: {type(exc).__name__}")
            else:
                if response.status_code < 400:
                    self._breaker.record_success()
                    if not response.content:
                        return None
                    return response.json()
                error = JSMError(
                    _kind(response.status_code),
                    f"{method} {path} -> HTTP {response.status_code}",
                    status=response.status_code,
                )
                retry_after = response.headers.get("retry-after")
                # A 429 was refused, so re-sending is safe; a 5xx may have been applied, so only
                # repeatable requests (GET, and PUTs of field values or label adds) go again.
                again = error.kind == "rate_limit" or method in _REPEATABLE
                if error.retryable and again and attempt < self._max_attempts:
                    self._breaker.record_failure()
                    delay = full_jitter(attempt, base_s=1.0, cap_s=30.0)
                    if retry_after and retry_after.isdigit():
                        delay = min(float(retry_after), 60.0)
                    self._sleep(delay)
                    continue
            if error.retryable:
                self._breaker.record_failure()
                # Only re-send in-process when the request certainly wasn't applied, or for reads;
                # an uncertain write goes back to run_once, which reconciles first.
                safe = error.kind == "connection" or method in _REPEATABLE
                if attempt < self._max_attempts and safe:
                    self._sleep(full_jitter(attempt, base_s=1.0, cap_s=30.0))
                    continue
            else:
                self._breaker.record_success()  # the service answered
            log.warning(
                "jsm call failed", extra={"kind": error.kind, "status": error.status, "path": path}
            )
            raise error

    # ------------------------------------------------------------------ JSMClient protocol

    def myself_account_id(self) -> str:
        if self._account_id is None:
            data = self._call("GET", "/rest/api/3/myself")
            self._account_id = str(data["accountId"])
        return self._account_id

    def require_write_identity(self) -> None:
        """Raise JSMIdentityError unless this token is CredDesk's own account."""
        check_write_identity(self.bot_account_id, self.myself_account_id())

    def get_issue(self, key: str) -> JSMIssue:
        data = self._call(
            "GET",
            f"/rest/api/3/issue/{self._key(key)}",
            params={"fields": "summary,description,status,reporter,labels,priority,*all"},
        )
        fields = data.get("fields") or {}
        reporter = fields.get("reporter") or {}
        return JSMIssue(
            key=data["key"],
            summary=str(fields.get("summary") or ""),
            status=str((fields.get("status") or {}).get("name") or ""),
            reporter_email=reporter.get("emailAddress"),
            fields=fields,
            labels=list(fields.get("labels") or []),
        )

    def add_comment(self, key: str, body: str, *, internal: bool) -> str:
        self.require_write_identity()
        data = self._call(
            "POST",
            f"/rest/servicedeskapi/request/{self._key(key)}/comment",
            json={"body": body, "public": not internal},
        )
        return str(data.get("id"))

    def find_comment(self, key: str, body: str, *, internal: bool) -> str | None:
        """Reconciliation after an unknown-outcome POST: CredDesk's own comment with this exact
        body and visibility. `body` comes back as raw text; author is the caller's account.
        GET /rest/servicedeskapi/request/{key}/comment (public, internal, start, limit; pages
        with isLastPage): https://dac-static.atlassian.com/cloud/jira/service-desk/swagger.v3.json
        An empty list can also mean "no permission to view", so absence is only trusted when
        this account can read the request (get_issue would have failed otherwise)."""
        path = f"/rest/servicedeskapi/request/{self._key(key)}/comment"
        own = self.myself_account_id()
        wanted = body.strip()
        start = 0
        while True:
            page = self._call(
                "GET", path, params={"public": "true", "internal": "true", "start": start,
                                     "limit": 100},
            ) or {}  # fmt: skip
            values = page.get("values") or []
            for c in values:
                author = (c.get("author") or {}).get("accountId")
                if (
                    author == own
                    and str(c.get("body") or "").strip() == wanted
                    and bool(c.get("public")) is (not internal)
                ):
                    return str(c.get("id"))
            if page.get("isLastPage", True) or not values:
                return None
            start += len(values)

    def set_fields(self, key: str, fields: dict[str, Any]) -> None:
        if self.mapping is None:
            raise JSMConfigError("config/jsm_mapping.yaml is missing: field writes are refused")
        jira_fields = dict(self.mapping.to_jira(name, value) for name, value in fields.items())
        self.require_write_identity()
        self._call("PUT", f"/rest/api/3/issue/{self._key(key)}", json={"fields": jira_fields})

    def add_labels(self, key: str, labels: list[str]) -> None:
        self.require_write_identity()
        self._call(
            "PUT",
            f"/rest/api/3/issue/{self._key(key)}",
            json={"update": {"labels": [{"add": label} for label in labels]}},
        )

    def transition(self, key: str, transition_name: str) -> None:
        path = f"/rest/api/3/issue/{self._key(key)}/transitions"
        self.require_write_identity()
        options = self._call("GET", path).get("transitions", [])
        match = next(
            (
                t
                for t in options
                if transition_name.lower()
                in {
                    str(t.get("name", "")).lower(),
                    str((t.get("to") or {}).get("name", "")).lower(),
                }
            ),
            None,
        )
        if match is None:
            raise JSMConfigError(f"no transition named {transition_name!r} is available")
        self._call("POST", path, json={"transition": {"id": str(match["id"])}})

    def changelog(self, key: str) -> list[ChangelogItem]:
        items: list[ChangelogItem] = []
        start = 0
        while True:
            page = self._call(
                "GET",
                f"/rest/api/3/issue/{self._key(key)}/changelog",
                params={"startAt": start, "maxResults": 100},
            )
            values = page.get("values", [])
            for history in values:
                author = history.get("author") or {}
                for item in history.get("items", []):
                    items.append(
                        ChangelogItem(
                            history_id=str(history.get("id")),
                            field=str(item.get("field")),
                            from_value=item.get("fromString"),
                            to_value=item.get("toString"),
                            author_account_id=str(author.get("accountId") or ""),
                            author_account_type=author.get("accountType"),
                            at=_parse_time(history.get("created")),
                        )
                    )
            start += len(values)
            if page.get("isLast", True) or not values:
                return items

    def sla_states(self, key: str) -> list[SLAState]:
        data = self._call("GET", f"/rest/servicedeskapi/request/{self._key(key)}/sla")
        states: list[SLAState] = []
        for value in data.get("values", []):
            cycle = value.get("ongoingCycle")
            if not cycle:
                continue
            states.append(
                SLAState(
                    metric=str(value.get("name")),
                    breached=bool(cycle.get("breached")),
                    remaining_ms=(cycle.get("remainingTime") or {}).get("millis"),
                    goal_ms=(cycle.get("goalDuration") or {}).get("millis"),
                    paused=bool(cycle.get("paused")),
                )
            )
        return states

    # ------------------------------------------------------------------ beyond the protocol

    def create_request(
        self,
        service_desk_id: str,
        request_type_id: str,
        summary: str,
        description: str,
        on_behalf_of: str | None = None,
    ) -> str:
        body: dict[str, Any] = {
            "serviceDeskId": service_desk_id,
            "requestTypeId": request_type_id,
            "requestFieldValues": {"summary": summary[:250], "description": description},
        }
        if on_behalf_of:
            body["raiseOnBehalfOf"] = on_behalf_of
        self.require_write_identity()
        data = self._call("POST", "/rest/servicedeskapi/request", json=body)
        key = str(data.get("issueKey"))
        self._key(key)  # the request must land in the sandbox project
        return key

    def search_updated(self, since: datetime | None, fields: list[str]) -> Iterator[dict[str, Any]]:
        """Issues in the sandbox project updated since `since`, oldest first."""
        jql = f"project = {self.project_key}"
        if since is not None:
            jql += f' AND updated >= "{since.astimezone(UTC):%Y-%m-%d %H:%M}"'
        jql += " ORDER BY updated ASC"
        token: str | None = None
        while True:
            body: dict[str, Any] = {"jql": jql, "fields": fields, "maxResults": 100}
            if token:
                body["nextPageToken"] = token
            page = self._call("POST", "/rest/api/3/search/jql", json=body)
            yield from page.get("issues", [])
            token = page.get("nextPageToken")
            if not token:
                return


def _parse_time(value: Any) -> datetime:
    if not value:
        return datetime.now(UTC)
    text = str(value)
    # Jira sends e.g. 2026-11-27T10:15:30.123+0000
    if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":
        text = text[:-2] + ":" + text[-2:]
    return datetime.fromisoformat(text)


def build_jsm_client(settings: Settings, **kwargs: Any) -> HttpJSMClient:
    token = settings.jsm_api_token.get_secret_value()
    if not (settings.jsm_base_url and settings.jsm_email and token):
        raise JSMConfigError("JSM_BASE_URL, JSM_EMAIL and JSM_API_TOKEN must be set")
    return HttpJSMClient(
        settings.jsm_base_url,
        settings.jsm_email,
        token,
        project_key=settings.jsm_project_key,
        mapping=FieldMapping.load(),
        bot_account_id=settings.jsm_bot_account_id,
        **kwargs,
    )
