# Multi-stage Dockerfile producing:
#   - target `server`: CPU-only Python image (serve-api, serve-mcp, run-worker, migrate, reindex)
#   - target `web`:    Glean-style static React SPA served by Nginx

FROM python:3.11-slim AS server
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY config/ ./config/
RUN pip install --upgrade pip && pip install .

EXPOSE 8000
CMD ["tracehound", "serve-api", "--host", "0.0.0.0", "--port", "8000"]

FROM node:20-alpine AS web-builder
WORKDIR /web
COPY web/package.json ./
RUN npm install
COPY web/ ./
RUN npm run build

FROM nginx:1.27-alpine AS web
COPY web/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=web-builder /web/dist /usr/share/nginx/html
EXPOSE 80
