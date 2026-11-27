"""HTTP edge controls (SPEC §26, §27).

- `install_tunnel_guard`: on the public tunnel host only `POST /webhooks/jsm` and `GET /health`
  answer; every other path and method gets a bare 404. The dashboard, `/portal`, assist, admin,
  metrics, reports and MCP stay reachable on localhost only.
- `mount_dashboard`: serves the built React app at `/dashboard` with an index.html fallback.
- `install_security_headers`, `install_cors`: response hardening and localhost-only CORS.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from app.core.settings import Settings

log = logging.getLogger(__name__)

# (method, path) pairs the tunnel host may reach. HEAD on /health is allowed for probes.
TUNNEL_ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {("POST", "/webhooks/jsm"), ("GET", "/health"), ("HEAD", "/health")}
)
HSTS = "max-age=31536000"
CORS_ORIGINS: tuple[str, ...] = ("http://localhost:8000", "http://localhost:5173")
DASHBOARD_PREFIX = "/dashboard"

# The SPA loads only its own bundled assets; Recharts renders inline SVG with inline styles.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

Next = Callable[[Request], Awaitable[Response]]


def _host_only(value: str | None) -> str:
    """Lowercase host without port or trailing dot; '' for empty input. Handles [IPv6]:port."""
    if not value:
        return ""
    host = value.split(",")[0].strip().lower()
    if host.startswith("["):
        end = host.find("]")
        host = host[1:end] if end != -1 else host[1:]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def tunnel_domain(settings: Settings) -> str:
    """The configured tunnel host, normalized (scheme and path stripped if someone added them)."""
    raw = (settings.ngrok_domain or "").strip()
    for prefix in ("https://", "http://"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix) :]
    return _host_only(raw.split("/", 1)[0])


def is_tunnel_request(request: Request, domain: str) -> bool:
    if not domain:
        return False
    hosts = {
        _host_only(request.headers.get("host")),
        _host_only(request.headers.get("x-forwarded-host")),
    }
    return domain in hosts


def tunnel_allows(method: str, path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    return (method.upper(), normalized) in TUNNEL_ALLOWED and path == normalized


def install_tunnel_guard(app: FastAPI, settings: Settings) -> None:
    domain = tunnel_domain(settings)
    if not domain:
        log.info("tunnel guard inactive: NGROK_DOMAIN is not set")
        return

    @app.middleware("http")
    async def tunnel_guard(request: Request, call_next: Next) -> Response:
        if not is_tunnel_request(request, domain):
            return await call_next(request)
        if not tunnel_allows(request.method, request.url.path):
            # Bare 404: no hint about which paths exist behind the tunnel.
            response = Response(status_code=404)
        else:
            response = await call_next(request)
        # The public host is HTTPS-only (TLS ends at the tunnel edge).
        response.headers.setdefault("Strict-Transport-Security", HSTS)
        return response


def install_security_headers(app: FastAPI) -> None:
    @app.middleware("http")
    async def security_headers(request: Request, call_next: Next) -> Response:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith(("/admin", "/metrics", "/reports", "/assist")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def install_cors(app: FastAPI) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(CORS_ORIGINS),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type", "X-Admin-Key", "X-CSRF-Token", "X-Trace-Id"],
        max_age=600,
    )


def mount_dashboard(app: FastAPI, dist_dir: Path) -> None:
    """Serve the dashboard build. Static files resolve strictly inside `dist_dir`; anything else
    under /dashboard falls back to index.html so client routes work."""
    index = dist_dir / "index.html"
    if not index.is_file():
        log.info(
            "dashboard build not found; /dashboard is not served", extra={"dist": str(dist_dir)}
        )
        return
    root = dist_dir.resolve()

    async def serve(path: str = "") -> Response:
        if path:
            candidate = (root / path).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                return FileResponse(candidate)
            if path.startswith("assets/"):
                return Response(status_code=404)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    app.add_api_route(DASHBOARD_PREFIX, serve, methods=["GET"], include_in_schema=False)
    app.add_api_route(
        DASHBOARD_PREFIX + "/{path:path}", serve, methods=["GET"], include_in_schema=False
    )
