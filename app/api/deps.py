"""Shared FastAPI dependencies.

`require_admin` protects the admin, metrics and reports APIs (SPEC §24, §27): the caller sends
`ADMIN_API_KEY` in the `X-Admin-Key` header, compared in constant time. A missing or weak key
(empty, the `.env.example` placeholder, or shorter than 16 characters) disables those APIs instead
of leaving them open: they answer 503 until a strong key is configured.
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Header, HTTPException, Request, status

from app.core.settings import Settings

ADMIN_KEY_HEADER = "X-Admin-Key"
MIN_ADMIN_KEY_LENGTH = 16
_PLACEHOLDER_KEYS = frozenset({"", "change-me"})


def admin_key_problem(settings: Settings) -> str | None:
    """Why the configured admin key is unusable, or None when it is strong enough."""
    key = settings.admin_api_key.get_secret_value()
    if key in _PLACEHOLDER_KEYS:
        return "ADMIN_API_KEY is not set"
    if len(key) < MIN_ADMIN_KEY_LENGTH:
        return f"ADMIN_API_KEY is shorter than {MIN_ADMIN_KEY_LENGTH} characters"
    return None


def require_admin(
    request: Request,
    x_admin_key: Annotated[str | None, Header(alias=ADMIN_KEY_HEADER)] = None,
) -> None:
    settings: Settings = request.app.state.settings
    if admin_key_problem(settings) is not None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "admin API disabled: configure a strong ADMIN_API_KEY",
        )
    expected = settings.admin_api_key.get_secret_value().encode()
    supplied = (x_admin_key or "").encode()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid admin key")
