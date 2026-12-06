# syntax=docker/dockerfile:1.7
# =============================================================================
# AI Workbench (Local-First Fast-GTM Edition) — Standalone Multi-Stage Image
# =============================================================================
# Build context: ./workbench (100% standalone; zero dependency on Tracehound)
#
# Standard build (uses any pre-fetched web/public/assets/pyodide/ if present):
#   docker build -t ai-workbench:local ./workbench
#
# Air-gapped / self-hosted Pyodide build (downloads Pyodide during build):
#   docker build \
#     --build-arg BUNDLE_PYODIDE=true \
#     --build-arg PYODIDE_VERSION=0.27.4 \
#     -t ai-workbench:local ./workbench
# =============================================================================

# -----------------------------------------------------------------------------
# Stage 1: Build React/TypeScript SPA + Self-Hosted pdf.js & Optional Pyodide
# -----------------------------------------------------------------------------
FROM node:22-slim AS web-builder

ARG BUNDLE_PYODIDE=false
ARG PYODIDE_VERSION=0.27.4
ARG PYODIDE_BASE_URL=""

WORKDIR /build/web

# Install Node dependencies first for optimal layer caching
COPY web/package.json web/package-lock.json ./
RUN npm ci

# Copy SPA source (including any pre-fetched web/public/assets/pyodide/ assets)
# and the deterministic Pyodide asset script
COPY web/ ./
COPY scripts/fetch-pyodide-assets.sh /build/scripts/fetch-pyodide-assets.sh

# Build SPA (vite.config.ts also copies self-hosted pdf.js CMaps & standard
# fonts into dist/assets/pdfjs/ so PDF rendering requires zero external CDN)
RUN npm run build && mkdir -p dist/assets/pyodide

# Optional build-time Pyodide bundling hook when not already pre-fetched into
# web/public/assets/pyodide/
RUN if [ "${BUNDLE_PYODIDE}" = "true" ] && [ ! -f dist/assets/pyodide/pyodide.js ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends ca-certificates curl python3 python3-pip \
      && chmod +x /build/scripts/fetch-pyodide-assets.sh \
      && PYODIDE_VERSION="${PYODIDE_VERSION}" PYODIDE_BASE_URL="${PYODIDE_BASE_URL}" \
         /build/scripts/fetch-pyodide-assets.sh /build/web/dist/assets/pyodide \
      && rm -rf /var/lib/apt/lists/*; \
    fi

# -----------------------------------------------------------------------------
# Stage 2: Minimal Stateless Python Runtime (workbench-gateway)
# -----------------------------------------------------------------------------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    TMPDIR=/tmp \
    WORKBENCH_HOST=0.0.0.0 \
    WORKBENCH_PORT=8080 \
    WORKBENCH_CONFIG_PATH=/app/config/gateway.yaml \
    WORKBENCH_CATALOG_PATH=/app/config/catalog.yaml \
    WORKBENCH_STATIC_DIR=/app/web/dist

# Create dedicated non-root user/group (UID/GID 10001) compatible with
# Kubernetes PodSecurity `restricted` and `readOnlyRootFilesystem: true`
RUN groupadd --gid 10001 workbench \
    && useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --no-create-home workbench

WORKDIR /app

# Install minimal runtime dependencies for workbench-gateway
COPY pyproject.toml ./
COPY src/workbench_gateway ./src/workbench_gateway
RUN pip install --no-cache-dir . \
    && python -m compileall -q /usr/local/lib/python3.12/site-packages/workbench_gateway

# Copy default gateway & catalog configuration and built SPA static bundle
COPY config/ ./config/
COPY --from=web-builder /build/web/dist ./web/dist

# Prepare read-only certificate mount point and ensure readable permissions
RUN mkdir -p /etc/workbench/certs \
    && chown -R 10001:10001 /app /etc/workbench/certs

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/live', timeout=3)"]

ENTRYPOINT ["uvicorn", "workbench_gateway.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
