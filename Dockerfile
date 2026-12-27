# syntax=docker/dockerfile:1.7
FROM node:24.15.0-bookworm-slim AS web-builder

WORKDIR /web
RUN corepack enable && corepack prepare pnpm@11.19.0 --activate
COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY web/index.html web/tsconfig.json web/tsconfig.app.json web/tsconfig.node.json ./
COPY web/vite.config.ts ./
COPY web/src ./src
COPY web/public ./public
RUN pnpm run build

FROM ghcr.io/astral-sh/uv:0.11.28 AS uv

FROM python:3.11.15-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

RUN groupadd --system --gid 10001 androidapm \
    && useradd --system --uid 10001 --gid androidapm --home-dir /nonexistent androidapm \
    && mkdir -p /var/lib/androidapm/artifacts \
    && chown 10001:10001 /var/lib/androidapm/artifacts

COPY pyproject.toml uv.lock README.md ./
RUN --mount=from=uv,source=/uv,target=/bin/uv uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN --mount=from=uv,source=/uv,target=/bin/uv uv sync --frozen --no-dev

COPY alembic.ini ./
COPY alembic ./alembic
COPY scripts ./scripts
COPY --from=web-builder /web/dist ./web/dist

USER 10001:10001
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/live', timeout=2)"]

CMD ["uvicorn", "androidapm_server.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--no-server-header"]
