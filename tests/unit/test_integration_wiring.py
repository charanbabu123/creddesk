"""Integration wiring: the real app factory mounts every router behind the tunnel guard, the
default span mask redacts PII for every tracer, and the worker registers its job handlers."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from app.tracing.base import default_mask
from tests.conftest import make_settings

TUNNEL = "creddesk-demo.example.test"


def _client() -> TestClient:
    settings = make_settings(
        ngrok_domain=TUNNEL,
        admin_api_key="k" * 32,
        database_url="postgresql+psycopg://u:p@127.0.0.1:1/none",
    )
    return TestClient(create_app(settings), raise_server_exceptions=False)


def test_every_router_is_mounted() -> None:
    paths = set(create_app(make_settings()).openapi()["paths"])
    for expected in (
        "/health",
        "/webhooks/jsm",
        "/assist/sessions",
        "/metrics/pages/{page}",
        "/reports/kb-gaps",
        "/reports/product-intel",
        "/admin/simulate/status-change",
    ):
        assert expected in paths, expected


def test_tunnel_host_reaches_only_webhook_and_health() -> None:
    client = _client()
    for method, path in (
        ("GET", "/metrics/pages/overview"),
        ("GET", "/dashboard/"),
        ("GET", "/assist/identities"),
        ("POST", "/admin/simulate/status-change"),
        ("GET", "/webhooks/jsm"),
        ("GET", "/docs"),
    ):
        response = client.request(method, path, headers={"Host": TUNNEL})
        assert response.status_code == 404, (method, path)
        assert response.content == b""
    # The webhook itself is reachable on the tunnel (it then fails its own checks).
    response = client.post("/webhooks/jsm", content=b"{}", headers={"Host": TUNNEL})
    assert response.status_code != 404


def test_admin_apis_require_the_key_on_localhost() -> None:
    client = _client()
    assert client.get("/metrics/pages/overview").status_code == 401
    assert client.get("/reports/kb-gaps").status_code == 401


def test_security_headers_are_set() -> None:
    response = _client().get("/no-such-path", headers={"Host": "localhost"})
    assert response.status_code == 404
    assert response.headers.get("X-Content-Type-Options") == "nosniff"


def test_default_span_mask_redacts_pii_everywhere() -> None:
    masked = default_mask(
        {"note": "SSN 123-45-6789, DOB 03/14/1980", "nested": ["ssn: 987-65-4321"], "n": 3}
    )
    text = str(masked)
    assert "123-45-6789" not in text
    assert "987-65-4321" not in text
    assert "03/14/1980" not in text
    assert masked["n"] == 3


def test_worker_registers_job_handlers() -> None:
    import app.analytics.sla_monitor
    import app.queue.handlers  # noqa: F401
    from app.queue.registry import HANDLERS

    assert {"jsm_event", "sla_monitor"} <= set(HANDLERS)
