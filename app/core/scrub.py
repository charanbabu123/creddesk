"""Shared scrubber for the gateway hostname, base URL and every configured secret (rule 18).

Used by the logging filter, `jobs.last_error`, probe output and trace export. The gateway is called
"[gateway]" wherever it would otherwise appear.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable
from typing import Any

GATEWAY_LABEL = "[gateway]"
SECRET_LABEL = "[redacted]"  # noqa: S105 (a label, not a password)
_MIN_SECRET_LEN = 6


class Scrubber:
    def __init__(self, hosts: Iterable[str] = (), secrets: Iterable[str] = ()) -> None:
        pairs: list[tuple[str, str]] = []
        for secret in secrets:
            if secret and len(secret) >= _MIN_SECRET_LEN:
                pairs.append((secret, SECRET_LABEL))
        for host in hosts:
            if host:
                pairs.append((host, GATEWAY_LABEL))
        # Longest first, so a base URL is replaced before the bare host inside it.
        pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
        self._patterns = [
            (re.compile(re.escape(value), re.IGNORECASE), label) for value, label in pairs
        ]

    @property
    def active(self) -> bool:
        return bool(self._patterns)

    def scrub(self, text: str) -> str:
        for pattern, label in self._patterns:
            text = pattern.sub(label, text)
        return text

    def scrub_obj(self, value: Any) -> Any:
        """Recursively scrub strings inside dicts, lists and tuples."""
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, dict):
            return {self.scrub_obj(k): self.scrub_obj(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return type(value)(self.scrub_obj(v) for v in value)
        return value

    def contains_sensitive(self, text: str) -> bool:
        return any(pattern.search(text) for pattern, _ in self._patterns)


_lock = threading.Lock()
_scrubber: Scrubber | None = None


def build_scrubber_from_settings(settings: Any) -> Scrubber:
    hosts: list[str] = []
    base = getattr(settings, "bifrost_base_url", "")
    host = getattr(settings, "gateway_host", "")
    if base:
        hosts.append(base)
    if host:
        hosts.append(host)
    return Scrubber(hosts=hosts, secrets=settings.secret_values())


def configure_scrubber(scrubber: Scrubber) -> None:
    global _scrubber
    with _lock:
        _scrubber = scrubber


def get_scrubber() -> Scrubber:
    """The process-wide scrubber; built lazily from settings on first use."""
    global _scrubber
    if _scrubber is None:
        with _lock:
            if _scrubber is None:
                from app.core.settings import get_settings

                _scrubber = build_scrubber_from_settings(get_settings())
    return _scrubber


def scrub(text: str) -> str:
    return get_scrubber().scrub(text)
