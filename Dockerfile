FROM node:22-slim AS web-builder

WORKDIR /build

COPY package.json package-lock.json ./
RUN npm ci

COPY web ./web
RUN npm run build

FROM python:3.13-slim-trixie

LABEL org.opencontainers.image.title="ARR Orchestrator" \
      org.opencontainers.image.description="Single-container orchestrator for release search and download submission across Prowlarr and ARR services."

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    ARR_DATABASE_PATH=/data/arr-orchestrator.db \
    ARR_ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY app ./app
COPY migrations ./migrations
COPY --from=web-builder /build/web/dist ./web/dist

RUN groupadd --system arr-orchestrator \
    && useradd --system --gid arr-orchestrator --home-dir /app --shell /usr/sbin/nologin arr-orchestrator \
    && mkdir -p /data \
    && chown -R arr-orchestrator:arr-orchestrator /data

VOLUME ["/data"]

USER arr-orchestrator

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; response = urllib.request.urlopen(\"http://127.0.0.1:8000/healthz\", timeout=3); raise SystemExit(0 if response.status == 200 else 1)"]

CMD ["/app/.venv/bin/uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers"]
