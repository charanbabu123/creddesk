"""Swagger UI and ReDoc get a page-specific CSP; every other page keeps the strict one."""

from __future__ import annotations

import base64
import hashlib
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.docs import DOCS_CDN, inline_script_hashes, install_api_docs
from app.core.settings import Settings
from app.core.tunnel import CSP, install_security_headers, install_tunnel_guard

DOMAIN = "creddesk-demo.example.test"


def _client() -> TestClient:
    app = FastAPI(title="CredDesk", docs_url=None, redoc_url=None)

    @app.get("/ping")
    def ping() -> dict[str, str]:
        return {"ok": "yes"}

    install_api_docs(app)
    install_security_headers(app)
    install_tunnel_guard(app, Settings(ngrok_domain=DOMAIN))
    return TestClient(app)


def _directives(csp: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in csp.split(";"):
        name, *values = part.split()
        out[name] = values
    return out


def test_inline_script_hashes_match_csp_hash_source_format() -> None:
    body = "const a = 1;\n"
    expected = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    html = f'<script src="{DOCS_CDN}/x.js"></script><script>{body}</script>'
    assert inline_script_hashes(html) == [f"'sha256-{expected}'"]


def test_swagger_csp_allows_the_cdn_and_exactly_its_inline_script() -> None:
    response = _client().get("/docs")
    assert response.status_code == 200
    html = response.text
    assert "SwaggerUIBundle" in html
    assert "/openapi.json" in html
    script_src = _directives(response.headers["content-security-policy"])["script-src"]
    assert DOCS_CDN in script_src
    assert "'unsafe-inline'" not in script_src
    assert "'unsafe-eval'" not in script_src
    inline = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(inline) == 1
    digest = base64.b64encode(hashlib.sha256(inline[0].encode()).digest()).decode()
    assert f"'sha256-{digest}'" in script_src
    # No third-party origin other than the CDN (favicon is a data URI, no OAuth redirect page).
    assert "fastapi.tiangolo.com" not in html
    assert "oauth2RedirectUrl" not in html


def test_redoc_csp_allows_the_cdn_and_its_worker_without_google_fonts() -> None:
    response = _client().get("/redoc")
    assert response.status_code == 200
    directives = _directives(response.headers["content-security-policy"])
    assert directives["script-src"] == [DOCS_CDN]
    assert directives["worker-src"] == ["blob:"]
    assert "fonts.googleapis.com" not in response.text


def test_other_pages_keep_the_strict_app_csp() -> None:
    response = _client().get("/ping")
    assert response.headers["content-security-policy"] == CSP


def test_docs_stay_off_the_tunnel_host() -> None:
    client = _client()
    for path in ("/docs", "/redoc", "/openapi.json"):
        response = client.get(path, headers={"host": DOMAIN})
        assert response.status_code == 404, path
        assert response.content == b""
