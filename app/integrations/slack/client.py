"""Slack incoming-webhook client (budget, breaker and SLA alerts).

Request: POST JSON `{"text": ..., "blocks"?: [...]}`; success is HTTP 200 with body `ok`; errors are
400/403/404 with codes such as `invalid_payload` or `no_service`; over 1 msg/s per channel ->
429 with `Retry-After`. https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/
https://docs.slack.dev/apis/web-api/rate-limits/

The webhook URL is a secret: it is never logged.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Protocol, runtime_checkable

import httpx

log = logging.getLogger(__name__)


class SlackError(Exception):
    pass


@runtime_checkable
class SlackClient(Protocol):
    def post(self, text: str, blocks: list[dict[str, Any]] | None = None) -> None: ...


class WebhookSlackClient:
    def __init__(
        self, webhook_url: str, *, timeout_s: float = 10.0, http: httpx.Client | None = None
    ) -> None:
        if not webhook_url:
            raise ValueError("SLACK_WEBHOOK_URL is not set")
        self._url = webhook_url
        self._http = http or httpx.Client(timeout=timeout_s)

    def post(self, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        payload: dict[str, Any] = {"text": text}
        if blocks:
            payload["blocks"] = blocks
        try:
            response = self._http.post(self._url, json=payload)
        except httpx.HTTPError as exc:
            raise SlackError(f"slack webhook transport error: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise SlackError(
                f"slack webhook returned {response.status_code}: {response.text[:100]}"
            )


class NullSlackClient:
    """Used when SLACK_WEBHOOK_URL is unset: logs instead of posting."""

    def __init__(self) -> None:
        self._warned = False
        self._lock = threading.Lock()

    def post(self, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        with self._lock:
            if not self._warned:
                self._warned = True
                log.warning("SLACK_WEBHOOK_URL not set; alerts are logged only")
        log.warning("alert (not sent to Slack)", extra={"alert_text": text})


class FakeSlackClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.messages: list[dict[str, Any]] = []
        self.fail = fail

    def post(self, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        if self.fail:
            raise SlackError("fake failure")
        self.messages.append({"text": text, "blocks": blocks})


def build_slack_client(webhook_url: str) -> SlackClient:
    return WebhookSlackClient(webhook_url) if webhook_url else NullSlackClient()
