"""Shared test helpers. Unit tests never touch the network or the database."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.core.scrub import Scrubber, configure_scrubber, get_scrubber
from app.core.settings import Settings

FAKE_GATEWAY = "https://gw-internal.example.test"
FAKE_GATEWAY_HOST = "gw-internal.example.test"
FAKE_KEY = "sk-test-0123456789abcdef"


def make_settings(**overrides: object) -> Settings:
    """Settings that ignore the developer's `.env`."""
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


@pytest.fixture
def settings() -> Settings:
    return make_settings(bifrost_base_url=FAKE_GATEWAY, bifrost_api_key=FAKE_KEY)


@pytest.fixture
def test_scrubber() -> Iterator[Scrubber]:
    """Installs a scrubber for the fake gateway host and key; restores the previous one after."""
    previous = get_scrubber()
    scrubber = Scrubber(hosts=[FAKE_GATEWAY, FAKE_GATEWAY_HOST], secrets=[FAKE_KEY])
    configure_scrubber(scrubber)
    try:
        yield scrubber
    finally:
        configure_scrubber(previous)
