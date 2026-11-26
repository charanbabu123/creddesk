"""Operational alerts to Slack, deduplicated per key (one alert per budget key, per breaker
opening...). With a database the dedupe goes through the `actions` table, so it holds across
processes; alert failures are logged, never raised."""

from __future__ import annotations

import logging
import threading

from sqlalchemy import Engine

from app.integrations.slack.client import SlackClient

log = logging.getLogger(__name__)


class Alerter:
    def __init__(self, slack: SlackClient, engine: Engine | None = None) -> None:
        self.slack = slack
        self.engine = engine
        self._sent: set[str] = set()
        self._lock = threading.Lock()

    def alert_once(self, dedupe_key: str, text: str) -> bool:
        """Post `text` unless an alert with this key was already sent. Returns True if posted."""
        with self._lock:
            if dedupe_key in self._sent:
                return False
            self._sent.add(dedupe_key)
        try:
            if self.engine is None:
                self.slack.post(text)
                return True
            from app.queue.actions import run_once

            result = run_once(
                self.engine,
                f"alert:{dedupe_key}",
                "slack_alert",
                None,
                lambda: self._post(text),
            )
            return result.executed
        except Exception:
            log.exception("alert failed", extra={"alert_key": dedupe_key})
            with self._lock:
                self._sent.discard(dedupe_key)
            return False

    def alert(self, text: str) -> None:
        """Post without dedupe (rare, already-throttled events)."""
        try:
            self.slack.post(text)
        except Exception:
            log.exception("alert failed")

    def _post(self, text: str) -> str:
        self.slack.post(text)
        return "posted"
