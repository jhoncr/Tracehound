# Tracehound Enterprise Deployment & Operations Guide

This guide covers deploying and operating **Tracehound** in production against a separate **on-premises vLLM GPU cluster**, using either **Kubernetes (Helm)** or **Docker Compose**.

---

## 1. Production Topology

Tracehound is designed so all application pods run **CPU-only** while heavy inference is offloaded over HTTPS/mTLS to an isolated on-prem vLLM GPU cluster:

- **`api`** (`tracehound serve-api`): FastAPI REST API (`/v1/*`), health probes (`/health/live`, `/health/ready`), Prometheus metrics (`/metrics`), and optionally Streamable HTTP MCP (`/mcp`).
- **`mcp`** *(optional split deployment, `tracehound serve-mcp`)*: Dedicated MCP-only pods when isolating IDE/agent workloads from interactive search traffic.
- **`worker`** (`tracehound run-worker`): Incremental connector ingestion (Postgres KB, Jira, Slack), batched vLLM embedding calls, DLQ retries, and Admin-triggered sync execution.
- **`web`** (unprivileged Nginx on port `8080`): Serves the Glean-style React SPA and reverse-proxies `/v1/`, `/mcp`, and `/health/` to `API_UPSTREAM`.
- **Persistence**: PostgreSQL 16 (watermarks, document hashes, advisory locks, `api_keys`, `sync_requests`, `sync_dlq`) and Qdrant v1.12+ (hybrid `int8` dense + sparse BM25 + atomic collection aliases).
- **External On-Prem vLLM GPU Cluster**: Separate endpoints for Embeddings (`/v1/embeddings`), optional Chat LLM (`/v1/chat/completions`), and optional Cross-Encoder Reranker (`/v1/rerank`).

Use the built-in enterprise configuration profile by setting:

```bash
TRACEHOUND_CONFIG_DIR=/app/config/production
```

---

## 2. On-Prem vLLM Cluster Integration

### 2.1 Recommended `vllm serve` Flags

Run dedicated vLLM instances (or model-specific pools behind your internal L7 load balancer) for each role so heavy ingestion batches never starve interactive RAG chat latency.

#### Embedding Server (Required)

```bash
vllm serve google/embeddinggemma-2 \
  --task embed \
  --host 0.0.0.0 \
  --port 8000 \
  --max-model-len 2048 \
  --gpu-memory-utilization 0.85 \
  --max-num-seqs 128 \
  --api-key "${VLLM_EMBEDDING_API_KEY}"
```

#### Chat LLM Server (Optional — enables `/v1/answer`)

```bash
vllm serve Qwen/Qwen2.5-14B-Instruct \
  --host 0.0.0.0 \
  --port 8000 \
  --tensor-parallel-size 2 \
  --max-model-len 16384 \
  --enable-prefix-caching \
  --gpu-memory-utilization 0.90 \
  --api-key "${VLLM_LLM_API_KEY}"
```

#### Cross-Encoder Reranker Server (Optional — improves precision after RRF)

```bash
vllm serve BAAI/bge-reranker-v2-m3 \
  --task score \
  --host 0.0.0.0 \
  --port 8000 \
  --max-model-len 1024 \
  --gpu-memory-utilization 0.80 \
  --api-key "${VLLM_RERANK_API_KEY}"
```

### 2.2 Critical vLLM Embedding Settings (`send_dimensions` & `truncate_prompt_tokens`)

| Setting (`models.yaml` / Env Var) | Recommended Value | Guidance |
|---|---|---|
| `send_dimensions` / `VLLM_EMBEDDING_SEND_DIMENSIONS` | `false` | **Keep `false` by default for vLLM.** Many vLLM embedding backends reject the OpenAI `dimensions` field with HTTP 400. When `false`, Tracehound omits `dimensions` from the request payload and applies client-side Matryoshka (MRL) truncation (`truncate_dimensions: true`) + L2 re-normalization (`normalize_embeddings: true`) if the returned vector length exceeds `dimensions`. Only set `true` if your specific vLLM build and MRL model explicitly support server-side `dimensions`. |
| `truncate_prompt_tokens` / `VLLM_EMBEDDING_TRUNCATE_PROMPT_TOKENS` | `<= --max-model-len` (e.g., `2048`) | Prevents vLLM from returning HTTP 400 when indexing unusually long stack traces or log chunks. Set this **less than or equal to** your embedding server's `--max-model-len` (e.g., `2048` for EmbeddingGemma-2, `512` for BGE-large, `8192` for BGE-M3). |
| `batch_size` / `VLLM_EMBEDDING_BATCH_SIZE` | `64` | Tune between `32` and `128` based on GPU VRAM and vLLM `--max-num-seqs`. |
| `max_concurrency` / `VLLM_EMBEDDING_MAX_CONCURRENCY` | `4`–`8` | Caps in-flight HTTP requests per Tracehound pod to prevent saturating the vLLM queue. |

### 2.3 Internal PKI (CA Bundle) & mTLS

Never set `MODEL_VERIFY_SSL=false` in production. Instead, mount your corporate CA bundle and optional mTLS client certificate:

- **Internal CA bundle**:
  - `MODEL_CA_BUNDLE_PATH=/etc/tracehound/certs/ca.crt` (applies to embedding & LLM clients)
  - `VLLM_RERANK_CA_BUNDLE_PATH=/etc/tracehound/certs/ca.crt`
  - `OIDC_CA_BUNDLE_PATH=/etc/tracehound/certs/ca.crt`
  - `QDRANT_CA_BUNDLE_PATH=/etc/tracehound/certs/ca.crt`
  - `CONNECTOR_CA_BUNDLE_PATH=/etc/tracehound/certs/ca.crt`
- **mTLS client certificate** (when the vLLM ingress enforces client certificate verification):
  - `MODEL_CLIENT_CERT_PATH=/etc/tracehound/certs/client/tls.crt`
  - `MODEL_CLIENT_KEY_PATH=/etc/tracehound/certs/client/tls.key`

In Kubernetes, simply configure `tls.caBundleConfigMap` and `tls.clientCertSecret` in your Helm values—the chart mounts the files and injects these environment variables automatically.

### 2.4 Preflight Verification (`tracehound check-models`)

Before directing traffic to a new environment (or after changing vLLM URLs/models/certificates), run the preflight check inside a server container or pod:

```bash
tracehound check-models
```

This verifies connectivity and model availability against:
1. PostgreSQL (`SELECT 1`)
2. Qdrant (`/readyz` / collections)
3. vLLM Embedding endpoint (`GET /v1/models` + configured model ID presence)
4. vLLM Chat LLM endpoint (when `llm.enabled=true`)
5. vLLM Reranker endpoint (when `reranker.enabled=true`)

The command exits with code `0` on success or `1` if any required dependency fails. You can also probe live model health via:
- `GET /health/ready?check_models=true` (unauthenticated readiness check including embedding cluster)
- `GET /v1/admin/models/health` (admin-only full latency & model-presence breakdown)

---

## 3. Enterprise Security Checklist

1. **Authentication Mode (`TRACEHOUND_AUTH_MODE`)**:
   - **Never run `TRACEHOUND_AUTH_MODE=none` in production.**
   - **`api_key` mode**: Bootstrap with `TRACEHOUND_ADMIN_API_KEY` in a Kubernetes Secret, then mint per-team or per-service DB-backed keys (stored as SHA-256 hashes in PostgreSQL `api_keys`):
     ```bash
     # Mint a standard search/MCP key (prints secret token once)
     tracehound api-key create --name "sre-mcp-clients"

     # Mint an admin key (can trigger syncs, inspect/retry DLQ, check model health)
     tracehound api-key create --name "platform-ops" --admin

     # Audit and revoke keys
     tracehound api-key list
     tracehound api-key revoke <key_id>
     ```
   - **`oidc` mode (Enterprise SSO / JWKS)**:
     ```bash
     TRACEHOUND_AUTH_MODE=oidc
     OIDC_ISSUER=https://sso.corp.internal/realms/engineering
     OIDC_JWKS_URL=https://sso.corp.internal/realms/engineering/protocol/openid-connect/certs
     OIDC_AUDIENCE=tracehound
     OIDC_ALGORITHMS=RS256,ES256
     OIDC_PRINCIPAL_CLAIM=groups
     OIDC_ADMIN_GROUPS=tracehound-admins,platform-sre
     OIDC_CA_BUNDLE_PATH=/etc/tracehound/certs/ca.crt
     ```
     *Note:* In `oidc` mode, `TRACEHOUND_ADMIN_API_KEY` (and DB-backed admin API keys) remain valid for CI/CD and automated admin tasks.
2. **MCP Endpoint Protection**:
   - `/mcp` (Streamable HTTP) is wrapped by Tracehound's ASGI auth middleware. Clients must send `Authorization: Bearer <api-key-or-jwt>`.
   - Caller principals are propagated to all MCP tools (`search_knowledge`, `get_document_context`, `ask_knowledge`).
3. **CORS & Security Headers**:
   - Always set explicit `CORS_ORIGINS` (e.g., `https://search.corp.internal`). Do not use `*` with `CORS_ALLOW_CREDENTIALS=true`.
   - Both the FastAPI app and Nginx (`web/nginx.conf`) emit `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and strict `Referrer-Policy` headers.
4. **Hardened Non-Root Containers**:
   - `server` image runs as non-root UID/GID `10001` (`tracehound`) with `readOnlyRootFilesystem: true` and `capabilities.drop: [ALL]` in Helm.
   - `web` image uses `nginxinc/nginx-unprivileged:1.27-alpine` running as UID `101` on port `8080`.
5. **Network Isolation**:
   - Enable `networkPolicy.enabled: true` in Helm and restrict egress strictly to CoreDNS, PostgreSQL, Qdrant, your on-prem vLLM cluster CIDR/namespace, and your IdP/connectors.
6. **Database & Vector Store Credentials**:
   - Use TLS (`sslmode=verify-full`) for `POSTGRES_DSN` and enable `QDRANT_API_KEY` + HTTPS on Qdrant in production.

---

## 4. Production Deployment

### 4.1 Kubernetes (Helm)

1. **Create Namespace, CA ConfigMap, mTLS Secret, and Application Secret**:

   ```bash
   kubectl create namespace tracehound

   # Internal corporate CA certificate
   kubectl -n tracehound create configmap corp-root-ca \
     --from-file=ca.crt=/path/to/corp-ca.pem

   # Optional mTLS client cert for vLLM cluster
   kubectl -n tracehound create secret tls vllm-mtls-client \
     --cert=/path/to/client.crt \
     --key=/path/to/client.key

   # Application secrets (never commit to Git)
   kubectl -n tracehound create secret generic tracehound-secrets \
     --from-literal=POSTGRES_DSN='postgresql://tracehound:STRONG_PASS@pg.internal:5432/tracehound?sslmode=verify-full&sslrootcert=/etc/tracehound/certs/ca.crt' \
     --from-literal=QDRANT_API_KEY='STRONG_QDRANT_KEY' \
     --from-literal=TRACEHOUND_ADMIN_API_KEY='th_admin_REPLACE_WITH_RANDOM_SECRET' \
     --from-literal=VLLM_EMBEDDING_API_KEY='vllm-embed-token' \
     --from-literal=VLLM_LLM_API_KEY='vllm-llm-token' \
     --from-literal=VLLM_RERANK_API_KEY='vllm-rerank-token' \
     --from-literal=JIRA_API_TOKEN='jira-pat-token'
   ```

2. **Customize Production Values**:

   Copy [deploy/helm/tracehound/values-production.example.yaml](../deploy/helm/tracehound/values-production.example.yaml) to `values-prod.yaml` and update image repositories, hostnames, vLLM URLs, OIDC/auth settings, and NetworkPolicy CIDRs.

3. **Install / Upgrade via Helm**:

   ```bash
   helm upgrade --install tracehound deploy/helm/tracehound \
     --namespace tracehound \
     -f values-prod.yaml
   ```

4. **Verify Rollout & Run Preflight**:

   ```bash
   kubectl -n tracehound rollout status deployment/tracehound-api
   kubectl -n tracehound rollout status deployment/tracehound-web
   kubectl -n tracehound rollout status deployment/tracehound-worker

   # Run vLLM + storage preflight from an API pod
   kubectl -n tracehound exec deploy/tracehound-api -- tracehound check-models
   ```

### 4.2 VM Deployment (Docker Compose)

1. Copy and populate the environment file:

   ```bash
   cp deploy/docker-compose/.env.example deploy/docker-compose/.env
   chmod 600 deploy/docker-compose/.env
   # Edit .env: set TRACEHOUND_CONFIG_DIR=/app/config/production, strong POSTGRES_PASSWORD,
   # TRACEHOUND_ADMIN_API_KEY, CORS_ORIGINS, and your VLLM_* URLs/tokens.
   ```

2. *(If using internal CA / mTLS certs)* Place certs in `/etc/tracehound/certs` on the host, uncomment the cert volume mount in `deploy/docker-compose/docker-compose.yml` for `migrate`, `api`, and `worker`, and set `MODEL_CA_BUNDLE_PATH=/etc/tracehound/certs/ca.crt` in `.env`.

3. Start the stack and run preflight:

   ```bash
   docker compose -f deploy/docker-compose/docker-compose.yml up -d --build
   docker compose -f deploy/docker-compose/docker-compose.yml exec api tracehound check-models
   ```

4. Mint initial team API keys:

   ```bash
   docker compose -f deploy/docker-compose/docker-compose.yml exec api \
     tracehound api-key create --name "engineering-default"
   ```

---

## 5. Zero-Downtime Embedding Model Swaps (Blue/Green Reindex & Rollback)

Because Qdrant dense vectors are bound to an embedding model's fingerprint (`provider + model + dimensions + prefixes`), changing embedding models requires a blue/green reindex. Tracehound automates this with zero search downtime via Qdrant collection aliases (`tracehound_active`).

### 5.1 Safe Two-Step Cutover

1. Update `VLLM_EMBEDDING_MODEL`, `VLLM_EMBEDDING_BASE_URL`, `VLLM_EMBEDDING_DIMENSIONS`, and prefixes in your staging/reindex job environment (do **not** swap the API deployment config yet if you want to validate first, or run the reindex with the new model env vars).
2. Run a shadow backfill **without** swapping the alias:

   ```bash
   tracehound reindex --no-swap
   ```

   This creates a new versioned collection (`tracehound_emb_<fingerprint>_v<N>`), indexes all enabled sources using the new embedding model, and leaves `tracehound_active` untouched.
3. Once validated, perform the atomic alias swap (or run backfill + swap in one step):

   ```bash
   tracehound reindex --swap
   ```

   Pass `--drop-old` **only** once you are confident you do not need fast rollback.
4. Roll the `api` / `worker` pods with the new embedding model configuration. Note that `/health/ready` automatically detects any fingerprint mismatch between the configured model and the active Qdrant collection and returns HTTP `503` to prevent mixed-vector queries.

### 5.2 Instant Rollback

If you detect relevance regressions after swapping, restore the previous collection atomically (requires that `--drop-old` was not used):

```bash
tracehound rollback --collection tracehound_emb_<previous_fingerprint>_v1
```

Then revert the embedding model env vars on your `api` and `worker` deployments and roll them out.

---

## 6. Observability, Alerting & DLQ Operations

### 6.1 Prometheus Metrics (`/metrics`)

Enable `metrics.serviceMonitor.enabled: true` in Helm (or scrape `:8000/metrics`). Key metrics exported by Tracehound:

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `tracehound_search_requests_total` | Counter | `interface`, `status` | REST & MCP hybrid search volume and error rate |
| `tracehound_search_latency_seconds` | Histogram | — | End-to-end hybrid search latency |
| `tracehound_answer_requests_total` | Counter | `interface`, `stream`, `status` | Grounded RAG `/v1/answer` volume and error rate |
| `tracehound_llm_ttft_seconds` | Histogram | — | Time-to-first-token from the on-prem vLLM chat cluster |
| `tracehound_model_request_duration_seconds` | Histogram | `role`, `operation`, `status` | Remote vLLM HTTP latency (`embedding`, `llm`, `reranker`) |
| `tracehound_model_retries_total` | Counter | `role` | Retry counts against vLLM (surfaces GPU saturation/5xx/429s) |
| `tracehound_qdrant_query_duration_seconds` | Histogram | `operation` | Qdrant hybrid query & document fetch latency |
| `tracehound_sync_docs_total` | Counter | `source`, `outcome` | Ingestion outcomes (`indexed`, `skipped`, `failed`) |
| `tracehound_sync_dlq_depth` | Gauge | `source` | Current dead-letter queue backlog per connector |
| `tracehound_sync_lag_seconds` | Gauge | `source` | Seconds since last successful sync per connector |

### 6.2 Recommended Alerts

- **High Search Error Rate**: `sum(rate(tracehound_search_requests_total{status!="ok"}[5m])) / sum(rate(tracehound_search_requests_total[5m])) > 0.05` for 5m.
- **High Search P95 Latency**: `histogram_quantile(0.95, sum(rate(tracehound_search_latency_seconds_bucket[5m])) by (le)) > 1.5` for 10m.
- **vLLM Cluster Retry Storm**: `sum by (role) (rate(tracehound_model_retries_total[5m])) > 1` for 5m (inspect vLLM GPU utilization and KV cache pressure).
- **DLQ Backlog Growing**: `tracehound_sync_dlq_depth > 25` for 15m.
- **Connector Sync Stale**: `tracehound_sync_lag_seconds > 7200` for 15m.

### 6.3 Admin API & DLQ Operations

All Admin endpoints require an admin API key or OIDC user in `OIDC_ADMIN_GROUPS` (also accessible via the **Admin** tab in the Web UI):

```bash
# Check live vLLM cluster health & latencies
curl -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  https://search.corp.internal/v1/admin/models/health

# Trigger an immediate incremental (or full) connector sync
curl -X POST -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"full_backfill": false}' \
  https://search.corp.internal/v1/admin/sync/jira

# Inspect Dead-Letter Queue entries
curl -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "https://search.corp.internal/v1/admin/dlq?limit=50"

# Requeue failed DLQ documents for immediate retry by the worker
curl -X POST -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"source": "jira"}' \
  https://search.corp.internal/v1/admin/dlq/retry
```
