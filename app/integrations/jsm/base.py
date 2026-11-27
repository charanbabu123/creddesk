"""Jira Service Management client interface (domain-level) and an in-memory fake.

The real client arrives in Phase 3, with every endpoint verified against Atlassian's docs. CredDesk
writes only allow-listed fields (config/jsm_fields.yaml) in the sandbox project, through its own
Atlassian account (CLAUDE.md rule 5).
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

AuthorType = Literal["customer", "agent", "automation", "creddesk"]


class JSMIssue(BaseModel):
    key: str
    summary: str
    status: str
    reporter_email: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    labels: list[str] = Field(default_factory=list)


class ChangelogItem(BaseModel):
    history_id: str
    field: str
    from_value: str | None
    to_value: str | None
    author_account_id: str
    # "atlassian" (licensed user), "customer" (portal customer) or "app"; None when unknown.
    author_account_type: str | None = None
    at: datetime


class SLAState(BaseModel):
    metric: str  # e.g. "time_to_first_response"
    breached: bool
    remaining_ms: int | None
    goal_ms: int | None
    paused: bool = False


@runtime_checkable
class JSMClient(Protocol):
    def myself_account_id(self) -> str: ...

    def get_issue(self, key: str) -> JSMIssue: ...

    def add_comment(self, key: str, body: str, *, internal: bool) -> str: ...

    def find_comment(self, key: str, body: str, *, internal: bool) -> str | None:
        """Id of CredDesk's own comment with this exact body and visibility, else None.
        Used to reconcile a comment whose earlier POST had an unknown outcome."""
        ...

    def set_fields(self, key: str, fields: dict[str, Any]) -> None: ...

    def add_labels(self, key: str, labels: list[str]) -> None: ...

    def transition(self, key: str, transition_name: str) -> None: ...

    def changelog(self, key: str) -> list[ChangelogItem]: ...

    def sla_states(self, key: str) -> list[SLAState]: ...


class FakeJSMClient:
    """In-memory JSM: records every write so tests can assert on side effects."""

    def __init__(self, account_id: str = "creddesk-bot") -> None:
        self.account_id = account_id
        self.issues: dict[str, JSMIssue] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.history: dict[str, list[ChangelogItem]] = {}
        self.slas: dict[str, list[SLAState]] = {}
        self._ids = itertools.count(1)

    def add_issue(self, issue: JSMIssue) -> None:
        self.issues[issue.key] = issue

    def myself_account_id(self) -> str:
        return self.account_id

    def get_issue(self, key: str) -> JSMIssue:
        return self.issues[key]

    def add_comment(self, key: str, body: str, *, internal: bool) -> str:
        comment_id = str(next(self._ids))
        self.comments.setdefault(key, []).append(
            {"id": comment_id, "body": body, "internal": internal}
        )
        return comment_id

    def find_comment(self, key: str, body: str, *, internal: bool) -> str | None:
        for c in self.comments.get(key, []):
            if c["body"].strip() == body.strip() and c["internal"] == internal:
                return str(c["id"])
        return None

    def set_fields(self, key: str, fields: dict[str, Any]) -> None:
        issue = self.issues[key]
        for name, value in fields.items():
            self._log(key, name, issue.fields.get(name), value)
            issue.fields[name] = value

    def add_labels(self, key: str, labels: list[str]) -> None:
        issue = self.issues[key]
        for label in labels:
            if label not in issue.labels:
                issue.labels.append(label)
                self._log(key, "labels", None, label)

    def transition(self, key: str, transition_name: str) -> None:
        issue = self.issues[key]
        self._log(key, "status", issue.status, transition_name)
        issue.status = transition_name

    def changelog(self, key: str) -> list[ChangelogItem]:
        return list(self.history.get(key, []))

    def sla_states(self, key: str) -> list[SLAState]:
        return list(self.slas.get(key, []))

    def _log(self, key: str, field: str, old: Any, new: Any) -> None:
        self.history.setdefault(key, []).append(
            ChangelogItem(
                history_id=str(next(self._ids)),
                field=field,
                from_value=None if old is None else str(old),
                to_value=None if new is None else str(new),
                author_account_id=self.account_id,
                at=datetime.now(UTC),
            )
        )
