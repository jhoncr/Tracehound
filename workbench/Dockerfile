# Multi-stage enterprise Dockerfile for Tracehound Workbench.
# Build from repository root:
#   docker build -f workbench/Dockerfile --target workbench-api -t tracehound-workbench-api:latest .
#   docker build -f workbench/Dockerfile --target workbench-worker -t tracehound-workbench-worker:latest .
#   docker build -f workbench/Dockerfile --target workbench-web -t tracehound-workbench-web:latest .
#   docker build -f workbench/Dockerfile --target sandbox-runner -t tracehound-sandbox-runner:latest .
#
# Targets:
#   - workbench-api:    Python 3.11-slim, non-root UID 10001, exposes 8001 (`workbench serve-api`)
#   - workbench-worker: Python 3.11-slim, non-root UID 10001 (`workbench run-worker`)
#   - workbench-web:    Node 22 builder -> unprivileged Nginx 1.27 on :8080
#   - sandbox-runner:   Hardened zero-credential non-root UID 10001 execution image (:8088)

# ---------------------------------------------------------------------------
# Stage 1: Shared Workbench Python Runtime Base (Python 3.11-slim, UID 10001)
# ---------------------------------------------------------------------------
FROM python:3.11-slim AS workbench-base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FASTEMBED_CACHE_PATH=/var/cache/workbench/fastembed \
    WORKBENCH_CONFIG_PATH=/app/config/workbench.yaml

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 workbench \
    && useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --create-home workbench \
    && mkdir -p /var/cache/workbench/fastembed /etc/workbench/certs /etc/workbench/sandbox-certs \
    && chown -R 10001:10001 /var/cache/workbench /etc/workbench

COPY workbench/pyproject.toml ./
COPY workbench/src/ ./src/
COPY workbench/config/ ./config/

RUN pip install --upgrade pip \
    && pip install --no-cache-dir . \
    && chown -R 10001:10001 /app

# ---------------------------------------------------------------------------
# Stage 2: Workbench Control-Plane API Server (UID 10001, port 8001)
# ---------------------------------------------------------------------------
FROM workbench-base AS workbench-api

USER 10001:10001
STOPSIGNAL SIGTERM
EXPOSE 8001

CMD ["workbench", "serve-api", "--host", "0.0.0.0", "--port", "8001"]

# ---------------------------------------------------------------------------
# Stage 3: Workbench Async Media/Vector/Reaper/GC Worker (UID 10001)
# ---------------------------------------------------------------------------
FROM workbench-base AS workbench-worker

USER 10001:10001
STOPSIGNAL SIGTERM
EXPOSE 9091

CMD ["workbench", "run-worker"]

# ---------------------------------------------------------------------------
# Stage 4: Workbench Web SPA Builder (Node 22 Alpine)
# ---------------------------------------------------------------------------
FROM node:22-alpine AS workbench-web-builder

WORKDIR /web
COPY workbench/web/package.json workbench/web/package-lock.json* ./
ENV NODE_OPTIONS="--dns-result-order=ipv4first"

RUN --mount=type=cache,target=/root/.npm \
    npm install --no-audit --no-fund \
      --maxsockets=5 \
      --fetch-retries=5 \
      --fetch-retry-mintimeout=20000 \
      --fetch-retry-maxtimeout=120000 \
      --fetch-timeout=120000

COPY workbench/web/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Stage 5: Unprivileged Nginx Web Server (UID 101, port 8080)
# ---------------------------------------------------------------------------
FROM nginxinc/nginx-unprivileged:1.27-alpine AS workbench-web

ENV API_UPSTREAM=workbench-api:8001 \
    S3_PUBLIC_ORIGIN=http://localhost:9000

# nginx-unprivileged runs envsubst automatically on /etc/nginx/templates/*.template
# into /etc/nginx/conf.d/ using environment variables (API_UPSTREAM, S3_PUBLIC_ORIGIN).
COPY workbench/web/nginx.conf /etc/nginx/templates/default.conf.template
COPY --from=workbench-web-builder /web/dist /usr/share/nginx/html

STOPSIGNAL SIGQUIT
EXPOSE 8080

# ---------------------------------------------------------------------------
# Stage 6: Hardened Zero-Credential Sandbox Runner (UID 10001, port 8088)
# ---------------------------------------------------------------------------
FROM python:3.11-slim AS sandbox-runner

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MPLBACKEND=Agg \
    MPLCONFIGDIR=/tmp/matplotlib \
    HOME=/workspace \
    TMPDIR=/tmp \
    SANDBOX_RUNNER_HOST=0.0.0.0 \
    SANDBOX_RUNNER_PORT=8088 \
    SANDBOX_WORKSPACE_DIR=/workspace \
    SANDBOX_TMP_DIR=/tmp

WORKDIR /workspace

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
         ca-certificates \
         curl \
         nodejs \
         npm \
         jq \
         libfreetype6 \
         libjpeg62-turbo \
         libpng16-16 \
         libwebp7 \
         fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --shell /bin/sh --home-dir /workspace --no-create-home sandbox \
    && mkdir -p /opt/sandbox-runner /workspace/inputs /workspace/outputs /etc/sandbox/certs /tmp \
    && chown -R 10001:10001 /workspace /etc/sandbox /tmp

COPY workbench/sandbox-image/ /opt/sandbox-runner/

RUN pip install --upgrade pip \
    && pip install --no-cache-dir -r /opt/sandbox-runner/requirements.txt \
    && chmod 0555 /opt/sandbox-runner/entrypoint.sh \
    && chmod 0444 /opt/sandbox-runner/runner.py \
    && chown -R 0:0 /opt/sandbox-runner

USER 10001:10001
STOPSIGNAL SIGTERM
EXPOSE 8088

ENTRYPOINT ["/opt/sandbox-runner/entrypoint.sh"]
