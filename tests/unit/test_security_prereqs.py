"""Phase 2 security prerequisites: PII guard on by default, uvicorn logs scrubbed, admin key."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.deps import ADMIN_KEY_HEADER, admin_key_problem, require_admin
from app.core.logging import configure_logging
from app.core.scrub import Scrubber
from app.guardrails.llm_guard import PIIBlocked, PIIGuardProvider
from app.integrations.llm.factory import build_llm_stack
from app.integrations.llm.fake import FakeProvider
from app.integrations.llm.provider import ChatRequest
from tests.conftest import FAKE_GATEWAY, FAKE_KEY, make_settings

WEBHOOK_TOKEN = "whk-0123456789abcdef-secret"
STRONG_KEY = "admin-key-0123456789abcdef"


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    saved_root = (list(root.handlers), root.level)
    saved = {
        name: (list(logging.getLogger(name).handlers), logging.getLogger(name).propagate)
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access")
    }
    yield
    root.handlers[:] = saved_root[0]
    root.setLevel(saved_root[1])
    for name, (handlers, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers[:] = handlers
        logger.propagate = propagate


def test_uvicorn_access_log_is_scrubbed_and_loses_its_query(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    # Simulate uvicorn's own dictConfig: a private handler and propagate=False.
    private = io.StringIO()
    access = logging.getLogger("uvicorn.access")
    access.handlers[:] = [logging.StreamHandler(private)]
    access.propagate = False

    configure_logging("INFO", Scrubber(hosts=[], secrets=[WEBHOOK_TOKEN, FAKE_KEY]))
    access.info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:50000",
        "POST",
        f"/webhooks/jsm?token={WEBHOOK_TOKEN}",
        "1.1",
        202,
    )
    logging.getLogger("uvicorn.error").error("boom with %s", WEBHOOK_TOKEN)

    err = capsys.readouterr().err
    assert private.getvalue() == ""  # uvicorn's own handler is gone
    records = [json.loads(line) for line in err.splitlines() if line.strip()]
    assert any("/webhooks/jsm" in r["message"] for r in records)
    assert WEBHOOK_TOKEN not in err
    assert "token=" not in err


def test_default_llm_stack_has_the_pii_guard() -> None:
    settings = make_settings(bifrost_base_url=FAKE_GATEWAY, bifrost_api_key=FAKE_KEY)
    stack = build_llm_stack(settings, use_db=False)
    assert isinstance(stack.transport.provider, PIIGuardProvider)


def test_pii_guard_checks_tools_and_extra_body() -> None:
    guard = PIIGuardProvider(FakeProvider())
    clean = [{"role": "user", "content": "hello"}]
    with pytest.raises(PIIBlocked):
        guard.chat(ChatRequest(model="m", messages=clean, extra_body={"note": "SSN 900-12-3456"}))
    with pytest.raises(PIIBlocked):
        guard.chat(
            ChatRequest(
                model="m",
                messages=clean,
                tools=[{"type": "function", "function": {"description": "DOB 01/02/1980 born"}}],
            )
        )
    assert guard.blocked == 2


def _admin_app(key: str) -> TestClient:
    app = FastAPI()
    app.state.settings = make_settings(admin_api_key=key)

    @app.get("/secret", dependencies=[Depends(require_admin)])
    def secret() -> dict[str, str]:
        return {"ok": "yes"}

    return TestClient(app)


@pytest.mark.parametrize("key", ["change-me", "", "short-key"])
def test_weak_admin_key_disables_admin_api(key: str) -> None:
    client = _admin_app(key)
    assert client.get("/secret", headers={ADMIN_KEY_HEADER: key}).status_code == 503


def test_admin_key_required_and_compared() -> None:
    client = _admin_app(STRONG_KEY)
    assert client.get("/secret").status_code == 401
    assert client.get("/secret", headers={ADMIN_KEY_HEADER: STRONG_KEY + "x"}).status_code == 401
    assert client.get("/secret", headers={ADMIN_KEY_HEADER: STRONG_KEY}).json() == {"ok": "yes"}
    assert admin_key_problem(make_settings(admin_api_key=STRONG_KEY)) is None
