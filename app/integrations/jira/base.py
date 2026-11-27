"""Jira (software projects) client interface for product-intelligence issues, plus a fake.

Real client in Phase 6; writes outside the sandbox need approval (CLAUDE.md rule 14).
"""

from __future__ import annotations

import itertools
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field


class NewIssue(BaseModel):
    project_key: str
    summary: str
    description: str
    issue_type: str = "Task"
    labels: list[str] = Field(default_factory=list)


class JiraIssueRef(BaseModel):
    key: str
    summary: str
    status: str = "To Do"


@runtime_checkable
class JiraClient(Protocol):
    def create_issue(self, issue: NewIssue) -> JiraIssueRef: ...

    def find_by_label(self, project_key: str, label: str) -> list[JiraIssueRef]: ...

    def update_issue(self, key: str, issue: NewIssue) -> JiraIssueRef: ...


class FakeJiraClient:
    def __init__(self) -> None:
        self.created: list[NewIssue] = []
        self.updated: list[tuple[str, NewIssue]] = []
        self._refs: dict[str, tuple[NewIssue, JiraIssueRef]] = {}
        self._ids = itertools.count(1)

    def create_issue(self, issue: NewIssue) -> JiraIssueRef:
        ref = JiraIssueRef(key=f"{issue.project_key}-{next(self._ids)}", summary=issue.summary)
        self.created.append(issue)
        self._refs[ref.key] = (issue, ref)
        return ref

    def find_by_label(self, project_key: str, label: str) -> list[JiraIssueRef]:
        return [
            ref
            for issue, ref in self._refs.values()
            if issue.project_key == project_key and label in issue.labels
        ]

    def update_issue(self, key: str, issue: NewIssue) -> JiraIssueRef:
        if key not in self._refs:
            raise KeyError(key)
        ref = JiraIssueRef(key=key, summary=issue.summary, status=self._refs[key][1].status)
        self._refs[key] = (issue, ref)
        self.updated.append((key, issue))
        return ref
