"""Inbound Jira system-webhook events: signature check, parsing and redaction (SPEC §10).

- Signature: `X-Hub-Signature: sha256=<hex HMAC-SHA256 of the raw body, keyed with
  JSM_WEBHOOK_SECRET>`, compared in constant time
  (https://developer.atlassian.com/cloud/jira/platform/webhooks/).
- Delivery id: `X-Atlassian-Webhook-Identifier`, the same across Jira's retries, so it is the
  dedupe key.
- Only the fields CredDesk needs are kept. Every string is redacted, account ids are hashed, and
  the raw body is never stored or logged.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.guardrails.redaction import redact_text

SIGNATURE_HEADER = "x-hub-signature"
DELIVERY_HEADER = "x-atlassian-webhook-identifier"
ACCEPTED_EVENTS = frozenset({"jira:issue_created", "jira:issue_updated", "comment_created"})
_DELIVERY_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_ISSUE_KEY = re.compile(r"^([A-Z][A-Z0-9]{1,9})-(\d{1,9})$")
MAX_TEXT = 2000


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256=").strip().lower())


def valid_delivery_id(value: str | None) -> bool:
    return bool(value and _DELIVERY_ID.match(value))


def account_hash(account_id: str | None) -> str | None:
    return hashlib.sha256(account_id.encode()).hexdigest()[:16] if account_id else None


def _text(value: Any, limit: int = MAX_TEXT) -> str | None:
    if value is None:
        return None
    return redact_text(str(value))[:limit]


@dataclass
class JsmEvent:
    event: str
    issue_key: str
    project_key: str
    author_account_id: str | None
    timestamp: datetime | None
    changelog: list[dict[str, str | None]] = field(default_factory=list)
    comment_id: str | None = None
    comment_body: str | None = None
    comment_public: bool | None = None

    def redacted_payload(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "issue_key": self.issue_key,
            "author": account_hash(self.author_account_id),
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "changelog": self.changelog,
            "comment": None
            if self.comment_id is None
            else {
                "id": self.comment_id,
                "public": self.comment_public,
                "body_redacted": self.comment_body,
            },
        }


class EventError(ValueError):
    """The payload doesn't have the shape of a Jira issue or comment event."""


def parse_event(payload: dict[str, Any]) -> JsmEvent:
    event = payload.get("webhookEvent")
    if not isinstance(event, str):
        raise EventError("missing webhookEvent")
    issue = payload.get("issue")
    if not isinstance(issue, dict) or not isinstance(issue.get("key"), str):
        raise EventError("missing issue key")
    match = _ISSUE_KEY.match(issue["key"])
    if match is None:
        raise EventError("malformed issue key")
    stamp = payload.get("timestamp")
    timestamp = (
        datetime.fromtimestamp(stamp / 1000, tz=UTC) if isinstance(stamp, int | float) else None
    )
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    author = user.get("accountId") if isinstance(user, dict) else None
    comment = payload.get("comment") if isinstance(payload.get("comment"), dict) else None
    parsed = JsmEvent(
        event=event,
        issue_key=issue["key"],
        project_key=match.group(1),
        author_account_id=author if isinstance(author, str) else None,
        timestamp=timestamp,
    )
    changelog = payload.get("changelog")
    if isinstance(changelog, dict) and isinstance(changelog.get("items"), list):
        for item in changelog["items"][:50]:
            if isinstance(item, dict):
                parsed.changelog.append(
                    {
                        "field": _text(item.get("field"), 100),
                        "from": _text(item.get("fromString"), 500),
                        "to": _text(item.get("toString"), 500),
                    }
                )
    if comment is not None:
        comment_author = comment.get("author")
        if isinstance(comment_author, dict) and isinstance(comment_author.get("accountId"), str):
            parsed.author_account_id = comment_author["accountId"]
        parsed.comment_id = str(comment.get("id")) if comment.get("id") is not None else None
        body = comment.get("body")
        parsed.comment_body = _text(body if isinstance(body, str) else _adf_text(body))
        jsd_public = comment.get("jsdPublic")
        parsed.comment_public = jsd_public if isinstance(jsd_public, bool) else None
    return parsed


def _adf_text(node: Any) -> str:
    """Plain text from an Atlassian Document Format body (comments via the v3 API are ADF)."""
    if isinstance(node, dict):
        text_value = node.get("text")
        if node.get("type") == "text" and isinstance(text_value, str):
            return text_value
        return " ".join(_adf_text(child) for child in node.get("content", []) or [])
    if isinstance(node, list):
        return " ".join(_adf_text(child) for child in node)
    return ""
