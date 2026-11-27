# syntax=docker/dockerfile:1.7
# One image, three entrypoints (SPEC §26): api, worker and mcp. Local deployment only (ADR-001).
# No secrets are baked in: everything comes from .env through docker compose `env_file` at runtime.
#
#   docker compose --profile tunnel up -d --build
#
# Pinned bases (exact tags, checked with `docker manifest inspect` on 2026-11-27):
#   node:22.21.1-bookworm-slim · python:3.12.12-slim-bookworm · ghcr.io/astral-sh/uv:0.13.8

# ---------------------------------------------------------------- dashboard build (React + Vite)
FROM node:22.21.1-bookworm-slim AS dashboard
WORKDIR /build
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

# ---------------------------------------------------------------- uv binary
FROM ghcr.io/astral-sh/uv:0.13.8 AS uv

# ---------------------------------------------------------------- python dependencies
FROM python:3.12.12-slim-bookworm AS deps
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Runtime dependencies only, exactly as locked.
RUN uv sync --frozen --no-dev --no-install-project

# ---------------------------------------------------------------- runtime
FROM python:3.12.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    HOME=/tmp \
    HF_HOME=/tmp/hf \
    CREDDESK_DASHBOARD_DIST=/app/dashboard/dist

RUN groupadd --system --gid 10001 creddesk \
    && useradd --system --uid 10001 --gid creddesk --home-dir /nonexistent --shell /usr/sbin/nologin creddesk

WORKDIR /app
COPY --from=deps /opt/venv /opt/venv
# Application code and the committed, non-secret inputs it reads at runtime.
COPY --chown=root:root alembic.ini pyproject.toml ./
COPY --chown=root:root app/ app/
COPY --chown=root:root config/ config/
COPY --chown=root:root seeds/ seeds/
COPY --chown=root:root evals/ evals/
COPY --chown=root:root discovery/ discovery/
COPY --chown=root:root kb_authored/ kb_authored/
COPY --chown=root:root kb_internal/ kb_internal/
COPY --chown=root:root docker/healthcheck.py docker/healthcheck.py
COPY --from=dashboard --chown=root:root /build/dist dashboard/dist

# Code is root-owned and read-only for the service user; writable state lives in Postgres,
# the mounted ./data volume and tmpfs /tmp.
USER creddesk:creddesk
EXPOSE 8000
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD ["python", "docker/healthcheck.py", "api"]

# Default entrypoint: the API. compose overrides `command` for worker, migrate and mcp.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"]
