# Tracehound

Internal hybrid knowledge and log search platform (~10 GB technical text / 5M–6M chunks) combining dense semantic search, BM25 + exact error-code retrieval, optional cross-encoder reranking, and optional single-turn grounded AI summaries.

Exposed via **REST API**, **MCP (Streamable HTTP)**, and a **Glean-style Web GUI**, deployable via **Docker Compose** (VM) or **Kubernetes** (Helm), with swappable **OpenAI-compatible models** targeting an external on-premises **vLLM** GPU cluster.

- Architecture specification: [docs/TRD.md](docs/TRD.md)
- Enterprise production deployment & operations guide: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)

## Architecture Overview

- **Backend (`src/tracehound/`)**: Hardened, non-root (UID `10001`) CPU-only Python image supporting:
  - `tracehound serve-api` — REST API (`/v1/*`), `/health/live`, `/health/ready`, `/metrics`, and authenticated `/mcp`
  - `tracehound serve-mcp` — Dedicated MCP-only server for split deployments
  - `tracehound run-worker` — Incremental connector ingestion, batched vLLM embedding, DLQ retries, and on-demand sync execution
  - `tracehound migrate` — PostgreSQL schema & Qdrant collection bootstrap
  - `tracehound reindex` / `tracehound rollback` — Zero-downtime blue/green Qdrant collection alias swaps
  - `tracehound check-models` — Preflight connectivity & model check for Postgres, Qdrant, and on-prem vLLM endpoints
  - `tracehound api-key create|list|revoke` — SHA-256 hashed PostgreSQL-backed API key management
- **Web GUI (`web/`)**: Search-first React + TypeScript + Tailwind SPA + Admin ops console served by unprivileged Nginx (port `8080`, `/nginx-health`).
- **Persistence**: **Qdrant** (dense `int8` + sparse BM25 + collection aliases) and **PostgreSQL** (connection-pooled state, watermarks, document hashes, advisory locks, `api_keys`, `sync_requests`, `sync_dlq`).
- **Models**: External on-prem vLLM cluster via OpenAI-compatible HTTP/HTTPS + optional mTLS (`/v1/embeddings`, optional `/v1/chat/completions`, optional `/v1/rerank`), with enterprise defaults in `config/production/`.

## Quick Start (Docker Compose)

```bash
cp deploy/docker-compose/.env.example deploy/docker-compose/.env
# Edit .env with your on-prem vLLM cluster URLs, auth mode, and credentials
docker compose -f deploy/docker-compose/docker-compose.yml up -d --build

# Run preflight check against Postgres, Qdrant, and vLLM endpoints
docker compose -f deploy/docker-compose/docker-compose.yml exec api tracehound check-models
```

- Web GUI: `http://localhost:8080`
- REST API Docs: `http://localhost:8000/docs`
- MCP Endpoint (Streamable HTTP): `http://localhost:8000/mcp`
- Prometheus Metrics: `http://localhost:8000/metrics`
- Qdrant Dashboard: `http://localhost:6333/dashboard`

## Production Kubernetes Deployment (Helm)

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for full enterprise setup (vLLM serving flags, internal CA/mTLS, OIDC SSO, API keys, HPA/PDB, NetworkPolicy, ServiceMonitor, and blue/green reindexing).

```bash
helm upgrade --install tracehound deploy/helm/tracehound \
  --namespace tracehound --create-namespace \
  -f deploy/helm/tracehound/values-production.example.yaml
```

## Local Test with Gemini AI Studio & SWE-bench Retrieval

A ready-to-use local testing profile lives in `config/local-gemini/` configured for:
- **Embeddings**: `gemini-embedding-2` (768d MRL) via Google AI Studio (`GEMINI_API_KEY`)
- **LLM**: `gemini-4-hydrogen` via Google AI Studio (`GEMINI_API_KEY`)
- **Data Source**: Local MTEB `SWEbenchCodeRetrieval` parquet dataset at `/home/dev/data/datasets/swebench-retrieval`

```bash
export GEMINI_API_KEY="your-google-ai-studio-api-key"
export SWEBENCH_REPOS="pallets/flask"   # Optional: start with 495 Flask files (omit for all 58,058 docs)

docker compose \
  -f deploy/docker-compose/docker-compose.yml \
  -f deploy/docker-compose/docker-compose.local-gemini.yml \
  up --build
```

Run the SWE-bench retrieval evaluation against your running API:

```bash
python3 eval/run_swebench_eval.py \
  --api-url http://localhost:8000 \
  --dataset-dir /home/dev/data/datasets/swebench-retrieval \
  --repos pallets/flask
```

## Local Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

export TRACEHOUND_CONFIG_DIR=config/local-gemini
export GEMINI_API_KEY="your-google-ai-studio-api-key"
export SWEBENCH_REPOS="pallets/flask"

tracehound migrate
tracehound check-models
tracehound run-worker --once
tracehound serve-api --reload
```
