# Technical Requirements Document (TRD): Tracehound — Hybrid Knowledge & Log Search Platform

## 1. Executive Summary & Target Specifications

**Tracehound** is an internal hybrid knowledge and log search platform designed to index and query **~10 GB of raw technical text** (Knowledge Base articles, Jira tickets, Slack threads, and raw log snippets). It combines dense semantic retrieval with exact lexical/error-code matching behind three first-class interfaces:

1. **REST API** — Primary programmatic integration for internal services and tooling.
2. **MCP Server** — Primary interface for AI coding agents, assistants, and automated workflows.
3. **Enterprise Search Web GUI** — Glean-style human interface with faceted filters, grouped results, formatted log viewers, and optional on-demand single-turn grounded AI summaries.

The platform runs identically via **Docker Compose** (single VM) or **Kubernetes** (Helm chart) and supports **swappable LLM, Embedding, and optional Reranker models**. By default, Tracehound connects to an external **self-hosted GPU cluster running vLLM** via OpenAI-compatible HTTP APIs.

### Scope Boundaries (v1)

* **Search-first v1:** Fast, accurate hybrid search (`< 200ms` p95) is the core product. LLM usage in v1 is strictly limited to optional, single-turn grounded answer synthesis (`/v1/answer`, MCP `ask_knowledge`, and an on-demand GUI card). Multi-turn chat and ingestion-time LLM enrichment are deferred to post-v1.
* **Internal-wide access in v1:** All indexed documents are accessible to authenticated internal users/services (`public:internal`) behind API keys or SSO. Document-level ACL fields and Qdrant payload indexes are included in the schema from Day 1 so granular RBAC can be enabled later without re-indexing.
* **External model inference:** Models live on a separate team-managed GPU cluster (vLLM). Tracehound containers are CPU-only, stateless (outside Qdrant and Postgres), and communicate with vLLM over internal HTTP(S) with connection pooling, retries, and timeouts.

| Parameter | Target Specification |
| --- | --- |
| **Deployment Modes** | Kubernetes (Helm chart) and Docker Compose (single VM) |
| **Access Interfaces** | REST API (OpenAPI), MCP (Streamable HTTP + optional stdio proxy), Web GUI (Glean-like SPA) |
| **Vector & Sparse Store** | Qdrant (`int8` scalar quantization, collection aliases for zero-downtime model swaps) |
| **State & Metadata Store** | PostgreSQL (watermarks, content hashes, distributed locks, DLQ, API keys, feedback) |
| **Dense Embedding Model** | Swappable via OpenAI-compatible `/v1/embeddings` on vLLM (default: **EmbeddingGemma 2**, 768d or 512d MRL) |
| **Sparse / Lexical Model** | Local FastEmbed BM25 (`Qdrant/bm25` with Qdrant IDF) + exact-token full-text index for log/ID fidelity |
| **LLM (Optional v1 RAG)** | Swappable via OpenAI-compatible `/v1/chat/completions` on vLLM (optional/bypassable; single-turn synthesis only) |
| **Reranker (Optional)** | Pluggable cross-encoder endpoint (vLLM `/v1/rerank` compatible; disabled by default) |
| **Estimated Volume** | ~10 GB raw text (~5M–6M vector chunks) |
| **Target Search Latency** | `< 200ms` (p95) for hybrid search + metadata filters |
| **Sync Freshness** | Configurable per source (e.g., 5–15 min for Jira/Slack, 30–60 min for KBs) |

### 1.1 Hardware & Capacity Sizing (~6M Chunks)

At ~10 GB raw text (~2.5B tokens) chunked to ~512 tokens with 10–15% overlap (~5.5M chunks):

| Component | Recommended Sizing (6M Chunks) | Notes |
| --- | --- | --- |
| **Qdrant** | 16–24 GB RAM, 4–8 vCPU, 60 GB NVMe SSD | ~4.6 GB for `int8` 768d vectors (`always_ram: true`), ~2 GB HNSW graph, ~3–4 GB sparse/payload indexes, remainder for OS page cache & rescoring. |
| **PostgreSQL** | 2–4 GB RAM, 2 vCPU, 20 GB SSD | Stores doc hashes (~500K–1M parent docs), sync watermarks, job logs, DLQ, and feedback records. |
| **Tracehound App (API/MCP/Worker)** | 2–4 GB RAM, 2–4 vCPU per replica | CPU-only and stateless; scales horizontally in Kubernetes. Local BM25 tokenization is CPU-light. |
| **vLLM GPU Cluster (External)** | Managed by ML/Infra team | Accessed over internal network via OpenAI-compatible HTTP APIs. |

---

## 2. System Architecture & Deployment Topologies

### 2.1 High-Level Architecture

```mermaid
flowchart LR
    subgraph Clients["Clients"]
        MCPClient["AI Agents / IDEs (MCP)"]
        APIClient["Internal Services (REST API)"]
        Human["Engineers (Web GUI)"]
    end

    subgraph App["Tracehound Application Layer (CPU-only)"]
        WebUI["Web GUI (Glean-like SPA)"]
        Gateway["API & MCP Service (FastAPI + Streamable HTTP MCP)"]
        Worker["Ingestion Worker (Connectors + Chunker + Pipeline)"]
    end

    subgraph ExternalGPU["External GPU Cluster (vLLM / OpenAI-Compatible)"]
        EmbedAPI["vLLM Embedding Endpoint (/v1/embeddings)"]
        LLMAPI["vLLM Chat Endpoint (/v1/chat/completions)"]
        RerankAPI["Optional vLLM Rerank Endpoint (/v1/rerank)"]
    end

    subgraph Data["Persistence Layer"]
        Qdrant["Qdrant (Dense + Sparse Vectors + Aliases)"]
        Postgres["PostgreSQL (State, Hashes, Locks, DLQ, Auth)"]
    end

    subgraph Sources["Upstream Data Sources"]
        PGSource["Postgres KBs"]
        Jira["Jira / REST APIs"]
        Slack["Slack Threads"]
    end

    Human --> WebUI --> Gateway
    APIClient --> Gateway
    MCPClient --> Gateway

    Gateway --> EmbedAPI
    Gateway --> LLMAPI
    Gateway --> RerankAPI
    Gateway --> Qdrant
    Gateway --> Postgres

    Worker --> PGSource
    Worker --> Jira
    Worker --> Slack
    Worker --> EmbedAPI
    Worker --> Qdrant
    Worker --> Postgres
```

### 2.2 Packaging & Runtime Modes

Two CPU-only container images cover both Docker Compose and Kubernetes:

1. `tracehound-server` (Python): Single image supporting explicit runtime commands:
   * `tracehound serve-api` — REST API + Search + optional single-turn RAG + Admin + mounted `/mcp` endpoint.
   * `tracehound serve-mcp` — Dedicated MCP-only process (optional in K8s for isolated scaling or network policies).
   * `tracehound run-worker` — Connector scheduler and ingestion pipeline.
   * `tracehound migrate` — Runs Postgres migrations and bootstraps Qdrant collection + alias (K8s `initContainer` / Helm hook or Compose startup).
   * `tracehound reindex` — Blue/green shadow backfill and alias swap when changing embedding models.
2. `tracehound-web` (Static SPA via Nginx): Glean-style Enterprise Search UI proxying `/v1/*` and `/mcp` (or routed via K8s Ingress).

### 2.3 Docker Compose (VM) vs. Kubernetes (Helm)

| Concern | Docker Compose (Single VM) | Kubernetes (Helm Chart) |
| --- | --- | --- |
| **Core Services** | `api`, `web`, `worker`, `qdrant`, `postgres` | Separate `Deployment`s for `api` (HPA), `web`, `worker`; `StatefulSet` or external managed Qdrant & Postgres |
| **Model Cluster** | External vLLM URLs via `.env` (no local GPU containers required) | External vLLM URLs via `ConfigMap` / `Secret` (with optional custom CA bundle mount for internal TLS) |
| **Routing & TLS** | Nginx/Caddy reverse proxy on VM | `Ingress` / `Gateway API` with TLS termination (`/` -> Web, `/v1/*` -> API, `/mcp` -> MCP) |
| **Secrets** | `.env` file / Docker secrets | Kubernetes `Secret` / External Secrets Operator |
| **Health & Lifecycle** | Docker `healthcheck` | `livenessProbe` (`/health/live`), `readinessProbe` (`/health/ready`), `PodDisruptionBudget`, graceful SIGTERM drain |
| **Sync Coordination** | Postgres advisory locks | Postgres advisory locks (safe across rolling updates and multiple worker replicas) |

---

## 3. Swappable Model Architecture (vLLM / OpenAI-Compatible Default)

All model integrations sit behind typed Python protocols configured via `config/models.yaml` with environment variable interpolation. The default provider is `openai_compatible`, tested against **vLLM** and compatible with TEI, Infinity, llama.cpp, Ollama, LiteLLM, OpenAI, and Azure/Vertex OpenAI-compatible gateways.

### 3.1 Configuration (`config/models.yaml`)

* **Embedding (`embedding`)**: `base_url`, `api_key`, `model`, optional `dimensions` (MRL truncation), `batch_size`, `max_concurrency`, `timeout_seconds`, `max_retries`, plus asymmetric `query_prefix` and `document_prefix_template` (required by models like EmbeddingGemma 2, E5, BGE, Nomic).
* **Sparse (`sparse`)**: Local in-process `Qdrant/bm25` via FastEmbed (deterministic, zero network hop).
* **LLM (`llm`)**: Optional (`enabled: true | false`); `base_url`, `api_key`, `model`, `temperature`, `max_tokens`, `timeout_seconds`. Pure hybrid search continues operating with zero degradation if `llm.enabled: false` or the vLLM chat endpoint is unavailable.
* **Reranker (`reranker`)**: Optional (`enabled: false` by default); supports vLLM `/v1/rerank` (and Cohere/Jina/TEI compatible endpoints).
* **Network Resilience (External GPU Cluster)**: Persistent `httpx.AsyncClient` connection pools, exponential backoff on `429`/`502`/`503`/`504`, configurable TLS CA bundle (`ca_bundle_path`), and bounded concurrency so bulk backfills never overwhelm shared team vLLM instances.

### 3.2 Zero-Downtime Embedding Model Swaps

> [!IMPORTANT]
> Changing the dense embedding model, vector dimension, or prompt prefix invalidates existing dense vectors. Mixing incompatible vectors in one Qdrant collection silently breaks retrieval quality.

Tracehound enforces safe model swaps via **Qdrant Collection Aliases**:

1. **Physical Collection Naming**: `tracehound_emb_<model_slug>_<dim>_v<N>` (e.g., `tracehound_emb_embeddinggemma2_768d_v1`).
2. **Active Alias**: All search reads and incremental writes target `tracehound_active`.
3. **Startup Fingerprint Guard**: `EmbeddingProvider.fingerprint()` hashes `(model, dimensions, query_prefix, document_prefix_template)`. On startup, `api` and `worker` verify the configured fingerprint matches the active collection's recorded fingerprint in Postgres and **fail fast** on mismatch.
4. **Blue/Green Re-index Workflow (`tracehound reindex`)**:
   * Creates a new physical collection for the target model config.
   * Backfills into the new collection while `tracehound_active` serves live traffic uninterrupted.
   * Validates quality with `eval/` (`Recall@10`, `MRR@10`, `NDCG@10`).
   * Atomically swaps Qdrant alias `tracehound_active` to the new collection; keeps the old collection briefly for instant rollback.

---

## 4. Access Interfaces (REST API, MCP & Web GUI)

### 4.1 REST API (FastAPI + OpenAPI)

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/v1/search` | `POST` | Hybrid search (Dense + Sparse RRF, exact-ID boost, optional rerank), `parent_doc_id` grouping, metadata filters, snippet highlighting. |
| `/v1/answer` | `POST` | Optional single-turn grounded RAG answer over top search hits (`stream: true` SSE or JSON) with inline `[1]` citations mapped to source URLs. |
| `/v1/documents/{parent_doc_id}` | `GET` | Retrieve document metadata and ordered chunks (`chunk_index` + `window` pagination for large logs/threads). |
| `/v1/sources` | `GET` | List registered connectors, available facet values, document counts, and last sync timestamps. |
| `/v1/feedback` | `POST` | Record click-through or thumbs up/down relevance feedback. |
| `/v1/admin/sync/{source}` | `POST` | Trigger an on-demand incremental sync or backfill (admin role). |
| `/v1/admin/dlq` | `GET` / `POST` | Inspect or retry dead-lettered documents (admin role). |
| `/health/live`, `/health/ready` | `GET` | Kubernetes liveness/readiness probes. |
| `/metrics` | `GET` | Prometheus metrics. |

### 4.2 MCP Server (First-Class Agent Interface)

* **Transport**: **Streamable HTTP** mounted at `/mcp` (network-native for K8s and Docker Compose) plus optional thin CLI `stdio` proxy (`tracehound mcp-proxy --url ...`) for local IDE/CLI tools.
* **MCP Tools**:
  1. `search_knowledge(query, source_types?, filters?, date_from?, date_to?, limit=10, group_by_doc=true)` — Token-efficient grouped results with `parent_doc_id`, `title`, `url`, `score`, `updated_at`, `metadata`, and top matched snippets (`chunk_index`).
  2. `get_document_context(parent_doc_id, chunk_index?, window=2)` — Expands neighboring chunks around a hit (or fetches the full doc/log block) without bloating agent context windows.
  3. `ask_knowledge(question, source_types?, filters?)` — Optional single-turn grounded answer with exact `parent_doc_id` and `url` citations (gracefully reports disabled when `llm.enabled: false`).
  4. `list_sources()` — Lets agents discover valid `source_type` values, facet keys, and sync freshness.
* **MCP Resources**:
  * `tracehound://documents/{parent_doc_id}` — Read-only Markdown view of a document.

### 4.3 Enterprise Search Web GUI (Glean-Style Experience)

A fast, search-first React + TypeScript + Tailwind SPA:

* **Search Bar & Facet Rail**: Instant keyboard navigation (`/` focus, `↑`/`↓` select, `Enter` open), source filter tabs (All, KB, Jira, Slack), metadata facet chips (`component`, `status`, `author`), recency filter, and shareable URL query state.
* **Grouped Document Cards**: One card per `parent_doc_id` with source badge, deep link to original ticket/KB/thread, freshness badge, metadata tags, query-highlighted snippets, and **"Expand context / Show N more matches"**.
* **Monospace Log Viewer**: Dedicated formatting for `chunk_type: "log"` snippets with error-level/code highlighting, wrap toggle, and one-click copy.
* **Optional Single-Turn AI Answer Card**: Opt-in / toggleable Glean-style summary card above search results (streams via `/v1/answer` without blocking raw results) with clickable `[1]` citation pills; hidden automatically if `llm.enabled: false`.
* **Admin Status View**: Connector health, last sync time, indexed counts, active model configuration, DLQ table, and manual sync trigger.

---

## 5. Security, Auth & Forward-Compatible ACLs

* **Auth Modes (`app.yaml`)**:
  * `none` — Local development / isolated internal network.
  * `api_key` — Bearer API keys (hashed in Postgres) for REST API and MCP clients.
  * `oidc` — Enterprise SSO (Okta, Google Workspace, Keycloak, Entra ID) for Web GUI, paired with JWT or API keys for API & MCP.
* **v1 Access Policy**: Internal-wide access (`acl_principals = ["public:internal"]`) for all authenticated users/services.
* **Future-Proof ACL Schema**: `acl_principals` (`list[str]`) is stored on every chunk and indexed in Qdrant (`keyword`) from Day 1, with `acl_enforcement: false` in v1. Enabling per-document RBAC later requires zero Qdrant schema migration.

---

## 6. Extensible Data Source Architecture (Plugin Pattern)

Adding a new data source requires implementing one `BaseConnector` subclass and registering it in `config/sources.yaml` without modifying `indexing/`, `search/`, `api/`, or `mcp/`.

### 6.1 Connector Interface (`BaseConnector`)

* `source_name: str` — Unique namespace (`kb_postgres`, `jira`, `slack`, `internal_api`).
* `fetch_updates(since: SyncCursor | None) -> Iterator[CanonicalDocument]` — Paginated/streaming generator to keep memory bounded on large backfills.
* `fetch_deleted_ids(since: SyncCursor | None) -> Iterator[str]` *(optional)* — Yields deleted/archived `external_id`s for Qdrant purge.
* `health_check() -> HealthStatus` — Validates credentials and upstream connectivity.

### 6.2 Canonical Document Schema

* `parent_doc_id` (`str`, required): `{source_name}:{external_id}` (e.g., `kb_postgres:KB-4021`, `jira:ENG-9912`).
* `source_type` (`str`, required): Connector namespace.
* `external_id` (`str`, required): Upstream record ID.
* `title` (`str`, required): Article title, ticket summary, or Slack thread header.
* `content` (`str`, required): Main body text (Markdown/plain).
* `log_snippets` (`list[str]`, optional): Extracted stack traces or raw log blocks preserved verbatim.
* `created_at` (`datetime | None`), `updated_at` (`datetime`, required, ISO-8601).
* `content_hash` (`str`, SHA-256): Canonical hash of `title + content + log_snippets`.
* `url` (`str`, required): Deep link to the source document.
* `acl_principals` (`list[str]`, default `["public:internal"]`).
* `metadata` (`dict[str, str | int | bool | list[str]]`): Filterable facets (`component`, `status`, `author`, `channel`, `product_version`, `labels`).

### 6.3 Initial Connector Roadmap

1. **Postgres KB Connector**: Keyset pagination on `(updated_at, id)` (`WHERE (updated_at, id) > (:wm_ts, :wm_id) ORDER BY updated_at ASC, id ASC`).
2. **Jira / Internal REST API Connector**: Bearer/OAuth2 refresh, `429`/`5xx` exponential backoff, cursor/JQL updated-time pagination, comment/log extraction.
3. **Slack Connector**: Thread-grouped ingestion (`slack:{channel_id}:{thread_ts}`) via `conversations.history` and `conversations.replies`.

---

## 7. Incremental Sync, Distributed Locking & Idempotent Replacement

### 7.1 PostgreSQL State Store & Concurrency

* `sync_state`: `source_name`, `collection_name`, `last_cursor` (JSONB), `last_run_status`, `last_success_at`.
* `document_registry`: `(collection_name, parent_doc_id) -> (content_hash, metadata_hash, sync_version, chunk_count, updated_at)`.
* `sync_dlq`: Failed `parent_doc_id`s, error summary, retry count, `next_retry_at`.
* **Advisory Locks**: `pg_try_advisory_lock(hashtext(source_name))` guarantees only one worker syncs a given source at a time across Docker Compose or multi-replica K8s deployments.
* **Lookback Overlap Window**: Queries `last_watermark - overlap_window` (default 2 minutes) to avoid missing late-committing upstream transactions; unchanged docs are cheaply skipped via `content_hash`.

### 7.2 Metadata-Only Fast Path & Hardened Versioned Swap

1. **Unchanged check**:
   * `content_hash` AND `metadata_hash` match -> **skip**.
   * `content_hash` matches, metadata/URL/ACL changed -> Qdrant `set_payload` by `parent_doc_id` filter (no re-embedding).
2. **Hardened Versioned Swap** (new or modified content):
   1. Generate monotonic `sync_version` (`int64` epoch microseconds).
   2. Chunk prose and log snippets; compute dense vectors (vLLM) + sparse vectors (FastEmbed BM25).
   3. Assign deterministic point IDs: `uuid5(NAMESPACE, f"{parent_doc_id}:{sync_version}:{chunk_index}")`.
   4. **Upsert** all chunks for the document into Qdrant (`wait=True` on final batch).
   5. **Delete stale chunks**:
      ```text
      DELETE WHERE parent_doc_id == "<parent_doc_id>" AND sync_version != <current_sync_version>
      ```
   6. **Commit** `document_registry` row in Postgres; advance `sync_state` watermark after batch completion.
3. **Crash & Failure Handling**:
   * Interrupted swaps leave `document_registry` pointing at the previous committed `sync_version`; the next sync or periodic orphan sweep deletes uncommitted chunks cleanly.
   * Individual document errors go to `sync_dlq` without halting the rest of the connector run.

---

## 8. Chunking, Exact Log Fidelity & Qdrant Schema

### 8.1 Chunking Strategy

* **Prose**: Hierarchical Markdown header/paragraph split -> recursive ~512 tokens with 10–15% overlap; prepend contextual header (`Title: ... | Source: ... | ID: ...`) for embedding.
* **Log Snippets**: Split on log timestamp boundaries, blank lines, or stack-frame boundaries (~300–500 tokens, 2–3 lines overlap) so stack traces and error codes remain intact. Tagged with `chunk_type: "log"` and sequential `chunk_index` / `total_chunks`.

### 8.2 Exact Error-Code & Identifier Fidelity

Standard BM25 stemmers can split or mangle error codes (`ERR_CONN_REFUSED`, `0x80040154`, `ENG-9912`). Tracehound pairs `Qdrant/bm25` sparse vectors with:
* A `keyword` payload index on `external_id` and `exact_tokens` (regex-extracted error codes, hex values, Jira keys, exception class names).
* A `text` full-text payload index on `chunk_text` for exact quoted-phrase and code-token matching.
* Automatic query detection that adds a boosted match branch when the query contains ticket IDs, error codes, or quoted strings.

### 8.3 Qdrant Collection Schema

* **`dense` vector**: `size=768` (or configured MRL dim), `Cosine`, `on_disk=True`, `ScalarQuantization(type="int8", quantile=0.99, always_ram=True)`.
* **`sparse` vector**: `modifier=IDF` (native BM25).
* **Payload Indexes**: `parent_doc_id` (`keyword`), `sync_version` (`integer`), `source_type` (`keyword`), `external_id` (`keyword`), `exact_tokens` (`keyword`), `acl_principals` (`keyword`), `chunk_type` (`keyword`), `chunk_index` (`integer`), `updated_at` (`datetime`), `metadata.component` (`keyword`), `metadata.status` (`keyword`), `metadata.author` (`keyword`), `chunk_text` (`text`).

### 8.4 Hybrid Search Pipeline

1. Embed query into `dense` (vLLM) and `sparse` (local FastEmbed BM25) concurrently.
2. Apply optional metadata/date filters (and ACL filter when enabled) inside Qdrant `prefetch`.
3. Execute `query_groups(group_by="parent_doc_id", group_size=3)` over `dense` prefetch (top 75, `rescore=True`, `oversampling=2.0`) + `sparse` prefetch (top 75) fused with **Reciprocal Rank Fusion (RRF)**.
4. Optionally apply exact-identifier boost or `RerankerProvider`.

---

## 9. Observability & Search Evaluation

* **Prometheus (`/metrics`)**: Query latency histograms (total, vLLM embed, Qdrant, optional LLM TTFT), QPS, sync lag per source, docs/sec, hash-skip ratio, DLQ depth.
* **Structured JSON Logging**: Request IDs, sync run IDs, vLLM retry counts.
* **Offline Evaluation Harness (`eval/`)**: Golden query dataset (~100–200 queries across error codes, ticket IDs, KB questions, log snippets) computing `Recall@10`, `MRR@10`, and `NDCG@10` before promoting any model or chunking change.

---

## 10. Phased Delivery Plan

| Phase | Scope | Acceptance Criteria |
| --- | --- | --- |
| **Phase 1: Core, vLLM Embeddings & First Source** | Postgres state store + advisory locks, Qdrant alias bootstrap (`int8` + BM25), `openai_compatible` vLLM EmbeddingProvider, `BaseConnector` + Postgres KB connector, hardened Versioned Swap, Docker Compose stack. | Modifying or shortening a KB article updates Qdrant within one sync cycle with zero orphan chunks; metadata-only updates skip re-embedding; model mismatch fails fast on startup. |
| **Phase 2: Hybrid Search API & MCP Server** | Hybrid search service (RRF + `parent_doc_id` grouping + exact error-code boost + metadata filters), FastAPI REST API, Streamable HTTP MCP server (`search_knowledge`, `get_document_context`, `list_sources`), API key auth, golden eval harness. | Conceptual queries and exact error codes/IDs both hit top-5 in `< 200ms` p95; MCP clients search and expand document context cleanly over HTTP. |
| **Phase 3: Glean-Style Web GUI & Optional Single-Turn RAG** | React/TypeScript/Tailwind Search GUI (search bar, facet rail, grouped cards, log viewer, admin status tab), optional `openai_compatible` vLLM LLMProvider + streaming `/v1/answer` + MCP `ask_knowledge` (toggleable/disableable). | Human users search, filter, inspect formatted log snippets, and optionally trigger grounded single-turn AI summaries; disabling or swapping LLM requires config changes only. |
| **Phase 4: Source Expansion, K8s & Production Ops** | Jira/REST and Slack thread connectors, DLQ retry API/UI, blue/green `reindex` command for embedding model swaps, OIDC SSO, Kubernetes Helm chart, Prometheus metrics & dashboards. | New connectors require zero changes to `indexing/`, `search/`, `api/`, or `mcp/`; zero-downtime embedding model swap verified; Helm chart deploys cleanly with HPA and probes. |
