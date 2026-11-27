"""Swagger UI (`/docs`) and ReDoc (`/redoc`) with a page-specific Content-Security-Policy.

The app-wide CSP (`app/core/tunnel.py`) allows same-origin scripts only. That blocks FastAPI's
default docs pages, which load Swagger UI and ReDoc from cdn.jsdelivr.net and start Swagger UI
with an inline script, so they rendered blank. These routes serve the same HTML, built with
FastAPI's own helpers (https://fastapi.tiangolo.com/how-to/custom-docs-ui-assets/), with a CSP
that allows exactly that CDN plus the SHA-256 of each inline script, hashed from the HTML being
served (https://www.w3.org/TR/CSP3/#grammardef-hash-source), so no 'unsafe-inline' scripts.

No other third-party origin is contacted: the favicon is an empty data URI and ReDoc runs without
Google Fonts. The tunnel guard still answers 404 for these paths on the public host.
"""

from __future__ import annotations

import base64
import hashlib
import re

from fastapi import FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse

DOCS_CDN = "https://cdn.jsdelivr.net"
SWAGGER_PATH = "/docs"
REDOC_PATH = "/redoc"
EMPTY_FAVICON = "data:,"
# Inline scripts only: `<script src=...>` has attributes and does not match.
_INLINE_SCRIPT = re.compile(r"<script>(.*?)</script>", re.DOTALL)


def inline_script_hashes(html: str) -> list[str]:
    """CSP hash sources for every inline <script> in `html` (SHA-256 of its exact UTF-8 text)."""
    return [
        "'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode() + "'"
        for body in _INLINE_SCRIPT.findall(html)
    ]


def _csp(script_src: list[str], extra: tuple[str, ...] = ()) -> str:
    directives = (
        "default-src 'none'",
        "script-src " + " ".join([DOCS_CDN, *script_src]),
        # Both UIs set inline style attributes; styles cannot run code.
        f"style-src {DOCS_CDN} 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        *extra,
    )
    return "; ".join(directives)


def swagger_page(openapi_url: str, title: str) -> tuple[str, str]:
    """(html, csp) for Swagger UI."""
    html = bytes(
        get_swagger_ui_html(
            openapi_url=openapi_url,
            title=f"{title} - Swagger UI",
            swagger_favicon_url=EMPTY_FAVICON,
            oauth2_redirect_url=None,
        ).body
    ).decode("utf-8")
    return html, _csp(inline_script_hashes(html))


def redoc_page(openapi_url: str, title: str) -> tuple[str, str]:
    """(html, csp) for ReDoc. Its standalone bundle runs search in a blob: web worker."""
    html = bytes(
        get_redoc_html(
            openapi_url=openapi_url,
            title=f"{title} - ReDoc",
            redoc_favicon_url=EMPTY_FAVICON,
            with_google_fonts=False,
        ).body
    ).decode("utf-8")
    return html, _csp(inline_script_hashes(html), extra=("worker-src blob:",))


def install_api_docs(app: FastAPI) -> None:
    """Serve /docs and /redoc. Create the app with `docs_url=None, redoc_url=None`."""
    openapi_url = app.openapi_url
    if not openapi_url:
        return
    swagger_html, swagger_csp = swagger_page(openapi_url, app.title)
    redoc_html, redoc_csp = redoc_page(openapi_url, app.title)

    # The security-headers middleware uses setdefault, so these page CSPs are kept.
    async def swagger() -> HTMLResponse:
        return HTMLResponse(swagger_html, headers={"Content-Security-Policy": swagger_csp})

    async def redoc() -> HTMLResponse:
        return HTMLResponse(redoc_html, headers={"Content-Security-Policy": redoc_csp})

    app.add_api_route(SWAGGER_PATH, swagger, methods=["GET"], include_in_schema=False)
    app.add_api_route(REDOC_PATH, redoc, methods=["GET"], include_in_schema=False)
