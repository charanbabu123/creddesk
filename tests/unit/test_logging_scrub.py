"""JSON logging fields and gateway-host / secret scrubbing."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest

from app.core.logging import GatewayScrubFilter, JsonFormatter, log_context
from app.core.scrub import Scrubber
from tests.conftest import FAKE_GATEWAY, FAKE_GATEWAY_HOST, FAKE_KEY


@pytest.fixture
def capture() -> Iterator[tuple[logging.Logger, io.StringIO]]:
    scrubber = Scrubber(hosts=[FAKE_GATEWAY, FAKE_GATEWAY_HOST], secrets=[FAKE_KEY])
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(scrubber))
    handler.addFilter(GatewayScrubFilter(scrubber))
    logger = logging.getLogger("tests.capture")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    yield logger, stream
    logger.handlers = []


def lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_json_fields_and_context(capture: tuple[logging.Logger, io.StringIO]) -> None:
    logger, stream = capture
    with log_context(ticket_key="CD-42", trace_id="trace-abc", job_id=7):
        logger.info("triaged", extra={"mode": "draft"})
    logger.info("outside")
    first, second = lines(stream)
    assert first["message"] == "triaged"
    assert (first["ticket_key"], first["trace_id"], first["job_id"], first["mode"]) == (
        "CD-42",
        "trace-abc",
        7,
        "draft",
    )
    assert first["level"] == "INFO"
    assert first["logger"] == "tests.capture"
    assert second["ticket_key"] is None
    assert second["trace_id"] is None


def test_gateway_host_and_key_are_scrubbed_everywhere(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = capture
    logger.info("calling %s/v1 with %s", FAKE_GATEWAY, FAKE_KEY)
    logger.warning("host in extra", extra={"target": FAKE_GATEWAY_HOST.upper()})
    try:
        raise RuntimeError(f"connect to {FAKE_GATEWAY_HOST} failed")
    except RuntimeError:
        logger.exception("boom")
    output = stream.getvalue()
    assert FAKE_GATEWAY_HOST not in output.lower()
    assert FAKE_KEY not in output
    assert "[gateway]" in output
    assert "[redacted]" in output


def test_scrubber_replaces_longest_match_first() -> None:
    scrubber = Scrubber(hosts=[FAKE_GATEWAY_HOST, FAKE_GATEWAY])
    assert scrubber.scrub(f"url={FAKE_GATEWAY}/v1") == "url=[gateway]/v1"
    assert scrubber.scrub_obj({"a": [FAKE_GATEWAY_HOST], "b": 3}) == {"a": ["[gateway]"], "b": 3}
    assert scrubber.contains_sensitive(f"x {FAKE_GATEWAY_HOST}")
    assert not scrubber.contains_sensitive("nothing here")


def test_short_secrets_are_ignored() -> None:
    assert not Scrubber(secrets=["abc"]).active
