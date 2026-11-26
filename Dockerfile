# Multi-stage enterprise Dockerfile producing:
#   - target `server`: Hardened, non-root CPU-only Python image
#                      (serve-api, serve-mcp, run-worker, migrate, reindex, rollback, check-models, api-key)
#   - target `web`:    Hardened, non-root Nginx (port 8080) serving the static React SPA + API/MCP reverse proxy

# ---------------------------------------------------------------------------
# Stage 1: Backend Server (Python 3.11 slim, non-root UID 10001)
# ---------------------------------------------------------------------------
FROM python:3.11-slim AS server

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FASTEMBED_CACHE_PATH=/var/cache/tracehound/fastembed

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 tracehound \
    && useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --create-home tracehound \
    && mkdir -p /var/cache/tracehound/fastembed /etc/tracehound/certs \
    && chown -R tracehound:tracehound /var/cache/tracehound /etc/tracehound

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY config/ ./config/

RUN pip install --upgrade pip \
    && pip install --no-cache-dir . \
    && chown -R tracehound:tracehound /app

USER tracehound
STOPSIGNAL SIGTERM
EXPOSE 8000

CMD ["tracehound", "serve-api", "--host", "0.0.0.0", "--port", "8000"]

# ---------------------------------------------------------------------------
# Stage 2: Web SPA Builder (Node 20 Alpine)
# ---------------------------------------------------------------------------
FROM node:20-alpine AS web-builder

WORKDIR /web
COPY web/package.json web/package-lock.json* ./
ENV NODE_OPTIONS="--dns-result-order=ipv4first"

RUN --mount=type=cache,target=/root/.npm \
    npm install --no-audit --no-fund \
      --maxsockets=5 \
      --fetch-retries=5 \
      --fetch-retry-mintimeout=20000 \
      --fetch-retry-maxtimeout=120000 \
      --fetch-timeout=120000

COPY web/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Stage 3: Unprivileged Nginx Web Server (UID 101, port 8080)
# ---------------------------------------------------------------------------
FROM nginxinc/nginx-unprivileged:1.27-alpine AS web

ENV API_UPSTREAM=api:8000

# nginx-unprivileged runs envsubst automatically on /etc/nginx/templates/*.template
# into /etc/nginx/conf.d/ using environment variables (API_UPSTREAM).
COPY web/nginx.conf /etc/nginx/templates/default.conf.template
COPY --from=web-builder /web/dist /usr/share/nginx/html

STOPSIGNAL SIGQUIT
EXPOSE 8080
