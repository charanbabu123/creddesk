"""Jira Cloud REST v3 client for product-intelligence issues (SPEC §19).

Writes go only to the configured engineering / support-ops projects, and only when the operator
runs `python -m app.intel.run --apply` with INTEL_DRY_RUN=false (CLAUDE.md rule 14: ask first).
Endpoints (Jira Cloud platform REST v3):
- Create issue: POST /rest/api/3/issue
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/#api-rest-api-3-issue-post
- Edit issue: PUT /rest/api/3/issue/{issueIdOrKey}
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/#api-rest-api-3-issue-issueidorkey-put
- Search (enhanced JQL): POST /rest/api/3/search/jql
  https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/#api-rest-api-3-search-jql-post
Descriptions use Atlassian Document Format (ADF), required by v3.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

import httpx

from app.core.backoff import full_jitter
from app.integrations.jira.base import JiraIssueRef, NewIssue

_PROJECT = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")
_LABEL = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_RETRYABLE = frozenset({429, 500, 502, 503, 504})


class JiraError(RuntimeError):
    pass


def adf(text: str) -> dict[str, Any]:
    """Plain text -> a minimal ADF document, one paragraph per line."""
    paragraphs = [
        {"type": "paragraph", "content": [{"type": "text", "text": line}]}
        for line in text.splitlines()
        if line.strip()
    ]
    return {"type": "doc", "version": 1, "content": paragraphs}


class HttpJiraClient:
    def __init__(
        self,
        base_url: str,
        email: str,
        api_token: str,
        *,
        allowed_projects: frozenset[str],
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 15.0,
        max_attempts: int = 4,
        sleep: Callable[[float], None] = time.sleep,
        bot_account_id: str = "",
    ) -> None:
        if not base_url.startswith("https://"):
            raise JiraError("Jira base URL must be https")
        self.allowed_projects = allowed_projects
        self.bot_account_id = bot_account_id
        self._account_id: str | None = None
        self._max_attempts = max_attempts
        self._sleep = sleep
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

    def _project(self, key: str) -> str:
        if not _PROJECT.match(key) or key not in self.allowed_projects:
            raise JiraError(f"project {key!r} is not an allowed product-intelligence project")
        return key

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._http.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                if attempt == self._max_attempts:
                    raise JiraError(f"{method} {path}: {type(exc).__name__}") from None
                self._sleep(full_jitter(attempt, base_s=1.0, cap_s=30.0))
                continue
            if response.status_code < 400:
                return response.json() if response.content else None
            if response.status_code in _RETRYABLE and attempt < self._max_attempts:
                self._sleep(full_jitter(attempt, base_s=1.0, cap_s=30.0))
                continue
            raise JiraError(f"{method} {path} -> HTTP {response.status_code}")
        raise JiraError("unreachable")  # pragma: no cover

    def require_write_identity(self) -> None:
        """Jira issues are written by CredDesk's own account only (CLAUDE.md rule 5)."""
        from app.integrations.jsm.client import check_write_identity

        if self._account_id is None:
            self._account_id = str(self._call("GET", "/rest/api/3/myself")["accountId"])
        check_write_identity(self.bot_account_id, self._account_id)

    def create_issue(self, issue: NewIssue) -> JiraIssueRef:
        fields = {
            "project": {"key": self._project(issue.project_key)},
            "summary": issue.summary[:250],
            "description": adf(issue.description),
            "issuetype": {"name": issue.issue_type},
            "labels": [label for label in issue.labels if _LABEL.match(label)],
        }
        self.require_write_identity()
        data = self._call("POST", "/rest/api/3/issue", json={"fields": fields})
        return JiraIssueRef(key=str(data["key"]), summary=issue.summary)

    def update_issue(self, key: str, issue: NewIssue) -> JiraIssueRef:
        self._project(key.split("-", 1)[0])
        self.require_write_identity()
        fields = {
            "summary": issue.summary[:250],
            "description": adf(issue.description),
            "labels": [label for label in issue.labels if _LABEL.match(label)],
        }
        self._call("PUT", f"/rest/api/3/issue/{key}", json={"fields": fields})
        return JiraIssueRef(key=key, summary=issue.summary)

    def find_by_label(self, project_key: str, label: str) -> list[JiraIssueRef]:
        if not _LABEL.match(label):
            raise JiraError("invalid label")
        jql = f'project = {self._project(project_key)} AND labels = "{label}"'
        data = self._call(
            "POST",
            "/rest/api/3/search/jql",
            json={"jql": jql, "fields": ["summary", "status"], "maxResults": 10},
        )
        return [
            JiraIssueRef(
                key=str(i["key"]),
                summary=str((i.get("fields") or {}).get("summary") or ""),
                status=str(((i.get("fields") or {}).get("status") or {}).get("name") or ""),
            )
            for i in data.get("issues", [])
        ]
