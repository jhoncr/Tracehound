# Tracehound

Internal hybrid knowledge and log search platform (~10 GB technical text / 5M–6M chunks) combining dense semantic search, BM25 + exact error-code retrieval, and optional single-turn grounded AI summaries.

Exposed via **REST API**, **MCP (Streamable HTTP)**, and a **Glean-style Web GUI**, deployable via **Docker Compose** (VM) or **Kubernetes** (Helm), with swappable **OpenAI-compatible models** (defaulting to an external **vLLM** GPU cluster).

See the full specification in [docs/TRD.md](docs/TRD.md).

## Architecture Overview

- **Backend (`src/tracehound/`)**: Single CPU-only Python image supporting `serve-api` (REST + `/mcp`), `serve-mcp`, `run-worker`, `migrate`, and `reindex`.
- **Web GUI (`web/`)**: Search-first React + TypeScript + Tailwind SPA served by Nginx.
- **Persistence**: **Qdrant** (dense `int8` + sparse BM25 + collection aliases) and **PostgreSQL** (watermarks, document hash registry, advisory locks, DLQ).
- **Models**: External vLLM cluster via OpenAI-compatible HTTP APIs (`/v1/embeddings`, optional `/v1/chat/completions`, optional `/v1/rerank`), configured in `config/models.yaml`.

## Quick Start (Docker Compose)

```bash
cp deploy/docker-compose/.env.example deploy/docker-compose/.env
# Edit .env with your vLLM cluster URLs and credentials
docker compose -f deploy/docker-compose/docker-compose.yml up --build
```

- Web GUI: `http://localhost:8080`
- REST API Docs: `http://localhost:8000/docs`
- MCP Endpoint (Streamable HTTP): `http://localhost:8000/mcp`
- Qdrant Dashboard: `http://localhost:6333/dashboard`

## Kubernetes Deployment (Helm)

```bash
helm upgrade --install tracehound deploy/helm/tracehound \
  --namespace tracehound --create-namespace \
  -f deploy/helm/tracehound/values.yaml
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
tracehound run-worker --once
tracehound serve-api --reload
```
