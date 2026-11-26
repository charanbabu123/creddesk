"""FastAPI app factory. Run with `uv run uvicorn app.main:app --reload`."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

from app.api import health
from app.core.logging import configure_logging, log_context
from app.core.scrub import build_scrubber_from_settings, configure_scrubber
from app.core.settings import Settings, get_settings
from app.db.session import make_engine

log = logging.getLogger("app.request")

TRACE_HEADER = "X-Trace-Id"
_TRACE_ID_OK = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    scrubber = build_scrubber_from_settings(settings)
    configure_scrubber(scrubber)
    configure_logging(scrubber=scrubber)

    app = FastAPI(title="CredDesk", version="0.1.0")
    app.state.settings = settings
    app.state.engine = make_engine(settings.database_url, connect_timeout_s=3)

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

    app.include_router(health.router)
    return app


app = create_app()
