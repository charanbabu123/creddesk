"""FastAPI app factory. Run with `uv run uvicorn app.main:app --reload`."""

from __future__ import annotations

import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, Request, Response

from app.api import admin, assist, health, metrics, reports, simulate, webhooks
from app.api.docs import install_api_docs
from app.core.logging import configure_logging, log_context
from app.core.ratelimit import RateLimiter
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import Settings, get_settings
from app.core.tunnel import (
    install_cors,
    install_security_headers,
    install_tunnel_guard,
    mount_dashboard,
)
from app.db.session import make_engine

log = logging.getLogger("app.request")

TRACE_HEADER = "X-Trace-Id"
DASHBOARD_DIST = Path(__file__).resolve().parents[1] / "dashboard" / "dist"
_TRACE_ID_OK = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _jsm_self_account_resolver(settings: Settings) -> Callable[[], str] | None:
    """Resolves CredDesk's own accountId lazily (first webhook), never at import time.

    With JSM_BOT_ACCOUNT_ID set, that id is the answer: it is the only account writes can come
    from (`check_write_identity`), so the loop guard needs no network call.
    """
    if settings.jsm_bot_account_id:
        bot = settings.jsm_bot_account_id
        return lambda: bot
    if not (settings.jsm_base_url and settings.jsm_email and settings.jsm_api_token):
        return None

    def resolve() -> str:
        from app.integrations.jsm.client import build_jsm_client

        with build_jsm_client(settings) as client:
            return client.myself_account_id()

    return resolve


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    scrubber = build_scrubber_from_settings(settings)
    configure_scrubber(scrubber)
    configure_logging(scrubber=scrubber)

    # /docs and /redoc are served by install_api_docs with their own CSP (app/api/docs.py).
    app = FastAPI(title="CredDesk", version="0.1.0", docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.engine = make_engine(settings.database_url, connect_timeout_s=3)
    # Jira retries quickly after failures; 120/min per client with a burst of 60 absorbs that.
    # Tunable for a backlog flush (WEBHOOK_RATE_PER_MINUTE, WEBHOOK_BURST); a 429 makes Jira retry.
    app.state.webhook_limiter = RateLimiter(
        rate_per_minute=settings.webhook_rate_per_minute, burst=settings.webhook_burst
    )
    app.state.jsm_self_account_id = None
    app.state.jsm_self_account_resolver = _jsm_self_account_resolver(settings)

    @app.middleware("http")
    async def trace_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get(TRACE_HEADER, "")
        trace_id = incoming if _TRACE_ID_OK.match(incoming) else uuid.uuid4().hex
        started = time.perf_counter()
        with log_context(trace_id=trace_id):
            response = await call_next(request)
            # Path only: query strings may carry a webhook secret (SPEC §10).
            log.info(
                "request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
        response.headers[TRACE_HEADER] = trace_id
        return response

    # Order matters: Starlette runs the last-added middleware first, so the tunnel guard
    # (added last) refuses non-allowlisted tunnel requests before anything else runs (SPEC 26).
    install_security_headers(app)
    install_cors(app)
    install_tunnel_guard(app, settings)

    app.include_router(health.router)
    app.include_router(reports.router)
    app.include_router(admin.router)
    app.include_router(webhooks.router)
    app.include_router(assist.router)
    app.include_router(metrics.router)
    app.include_router(simulate.router)
    install_api_docs(app)
    mount_dashboard(app, Path(os.environ.get("CREDDESK_DASHBOARD_DIST", str(DASHBOARD_DIST))))
    return app


app = create_app()
