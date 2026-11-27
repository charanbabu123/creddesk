"""Tunnel path allowlist, security headers, CORS and dashboard serving (SPEC §26, §27)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.settings import Settings
from app.core.tunnel import (
    install_cors,
    install_security_headers,
    install_tunnel_guard,
    mount_dashboard,
    tunnel_allows,
    tunnel_domain,
)

DOMAIN = "creddesk-demo.example.test"


def _app(domain: str = DOMAIN, dist: Path | None = None) -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/jsm")
    def webhook() -> dict[str, str]:
        return {"outcome": "accepted"}

    @app.get("/webhooks/jsm")
    def webhook_get() -> dict[str, str]:
        return {"outcome": "get"}

    @app.get("/admin/kb/search")
    def admin() -> dict[str, str]:
        return {"secret": "admin"}

    @app.get("/metrics/pages/overview")
    def metrics() -> dict[str, str]:
        return {"page": "overview"}

    if dist is not None:
        mount_dashboard(app, dist)
    install_security_headers(app)
    install_tunnel_guard(app, Settings(ngrok_domain=domain))
    install_cors(app)
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_app())


@pytest.mark.parametrize(
    "host", [DOMAIN, DOMAIN.upper(), f"{DOMAIN}:443", f"{DOMAIN}.", "Creddesk-Demo.Example.Test:80"]
)
def test_tunnel_host_only_reaches_allowed_paths(client: TestClient, host: str) -> None:
    assert client.get("/health", headers={"host": host}).status_code == 200
    assert client.post("/webhooks/jsm", headers={"host": host}).status_code == 200
    for path in ("/admin/kb/search", "/metrics/pages/overview", "/dashboard", "/docs", "/"):
        response = client.get(path, headers={"host": host})
        assert response.status_code == 404, path
        assert response.content == b""


def test_tunnel_host_method_is_checked(client: TestClient) -> None:
    assert client.get("/webhooks/jsm", headers={"host": DOMAIN}).status_code == 404
    assert client.post("/health", headers={"host": DOMAIN}).status_code == 404
    # Trailing-slash or encoded variants never slip through.
    assert client.post("/webhooks/jsm/", headers={"host": DOMAIN}).status_code == 404


def test_forwarded_host_counts_as_tunnel(client: TestClient) -> None:
    headers = {"host": "api:8000", "x-forwarded-host": DOMAIN}
    assert client.get("/admin/kb/search", headers=headers).status_code == 404
    assert client.get("/health", headers=headers).status_code == 200


def test_tunnel_responses_carry_hsts_and_localhost_does_not(client: TestClient) -> None:
    for response in (
        client.get("/health", headers={"host": DOMAIN}),
        client.get("/admin/kb/search", headers={"host": DOMAIN}),
    ):
        assert response.headers["strict-transport-security"].startswith("max-age=")
    local = client.get("/health", headers={"host": "localhost:8000"})
    assert "strict-transport-security" not in local.headers


def test_real_health_route_answers_head_through_the_tunnel() -> None:
    from app.api.health import router

    app = FastAPI()
    app.state.engine = object()
    app.include_router(router)
    install_tunnel_guard(app, Settings(ngrok_domain=DOMAIN))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("app.api.health.db_is_up", lambda engine: True)
        response = TestClient(app).head("/health", headers={"host": DOMAIN})
    assert response.status_code == 200


def test_localhost_reaches_everything(client: TestClient) -> None:
    assert client.get("/admin/kb/search", headers={"host": "localhost:8000"}).status_code == 200
    assert client.get("/webhooks/jsm", headers={"host": "127.0.0.1"}).status_code == 200


def test_guard_is_noop_without_domain() -> None:
    client = TestClient(_app(domain=""))
    assert client.get("/admin/kb/search", headers={"host": DOMAIN}).status_code == 200


def test_domain_normalization() -> None:
    assert tunnel_domain(Settings(ngrok_domain="https://Demo.Example.Test/")) == "demo.example.test"
    assert tunnel_domain(Settings(ngrok_domain="")) == ""
    assert tunnel_allows("post", "/webhooks/jsm")
    assert not tunnel_allows("POST", "/webhooks/jsm/extra")


def test_security_headers(client: TestClient) -> None:
    response = client.get("/admin/kb/search")
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"


def test_cors_allows_only_local_dashboard(client: TestClient) -> None:
    ok = client.options(
        "/metrics/pages/overview",
        headers={"origin": "http://localhost:5173", "access-control-request-method": "GET"},
    )
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    bad = client.options(
        "/metrics/pages/overview",
        headers={"origin": "https://evil.example.test", "access-control-request-method": "GET"},
    )
    assert "access-control-allow-origin" not in bad.headers


def test_dashboard_spa_fallback(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>spa</html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    client = TestClient(_app(dist=dist))
    assert client.get("/dashboard").text == "<html>spa</html>"
    assert client.get("/dashboard/portal").text == "<html>spa</html>"
    assert client.get("/dashboard/assets/app.js").text == "console.log(1)"
    assert client.get("/dashboard/assets/missing.js").status_code == 404
    traversal = client.get("/dashboard/..%2Fsecret.txt")
    assert "nope" not in traversal.text
    # On the tunnel host the dashboard is never served.
    assert client.get("/dashboard", headers={"host": DOMAIN}).status_code == 404


def test_missing_dist_is_noop(tmp_path: Path) -> None:
    client = TestClient(_app(dist=tmp_path / "missing"))
    assert client.get("/dashboard").status_code == 404
