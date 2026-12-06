# Tracehound Workbench

Okta-authenticated internal AI workspace living alongside Tracehound in this monorepo (`workbench/`), designed as an independently deployable application for 5,000+ employees.

- Architecture & Technical Requirements Document: [workbench/docs/TRD.md](docs/TRD.md)
- Production Kubernetes Deployment (Helm): [deploy/helm/tracehound-workbench/README.md](../deploy/helm/tracehound-workbench/README.md)
- Companion Search Engine TRD: [docs/TRD.md](../docs/TRD.md)

## 1. What is Tracehound Workbench?

**Tracehound** (`src/tracehound/`, `web/`) stays strictly focused as a fast (`< 200ms` p95), low-blast-radius enterprise hybrid search engine and Streamable HTTP `/mcp` server holding high-privilege ingestion credentials. **Tracehound Workbench** (`workbench/`) is a separate control-plane and execution-plane application that consumes Tracehound as a built-in search API backend and org-catalog MCP server while adding multi-turn AI collaboration on untrusted user uploads and code execution.

| Dimension | Tracehound (Search Backend) | Tracehound Workbench (`workbench/`) |
| --- | --- | --- |
| **Role** | `< 200ms` hybrid search, incremental connectors, `/mcp` knowledge server | Unified Search + Projects/Rooms, multi-turn agents, S3 artifacts, Skills, custom MCPs, code sandboxes |
| **Trust Boundary** | Ingestion secrets (Jira/KB/Slack/Qdrant write), tight egress | Untrusted uploads, LLM-generated code in isolated sandboxes, allowlisted internal MCPs |
| **Integration** | Exposes `/v1/search`, `/v1/documents`, `/v1/sources`, `/v1/feedback`, `/v1/answer`, `/mcp` | Proxies Search API and consumes `/mcp` as a built-in org-catalog MCP (forwarding caller Okta JWT) |

### Key v1 Capabilities

- **Unified Enterprise Search**: Cookie-authenticated proxy over Tracehound Search with grouped cards, log snippet viewers, optional single-turn AI summaries, and one-click **Pin to Room**.
- **Projects / Rooms**: Multi-tenant collaborative workspaces with Okta user & group RBAC (`owner`, `editor`, `viewer`), custom `system_instructions`, pinned Tracehound docs, and multi-turn SSE agent chats.
- **Skills (`SKILL.md`)**: YAML-frontmatter Markdown playbooks with strict `yaml.safe_load` validation, version history, private/group/org-wide sharing, and progressive disclosure via `load_skill(slug)`.
- **Internal MCP Registry**: Built-in org-catalog Tracehound MCP (auto-approved read tools) plus admin-curated and custom internal Streamable HTTP / SSE MCP servers with SSRF protection, per-user encrypted secrets, and DB-backed Human-in-the-Loop (HITL) approvals.
- **Rich Artifacts (Nutanix Objects S3 / MinIO)**: Versioned text, Markdown, code, JSON, CSV, logs, sandboxed HTML/SVG previews, PDFs (page-level `pypdf` extraction + room-scoped Qdrant hybrid search), and raster images (Pillow `thumb.webp` thumbnails, lightbox, vision attachments).
- **Ephemeral Zero-Credential Sandboxes**: Isolated Python/Node/bash execution (`gVisor`/`Kata` Kubernetes warm pools in production, Docker `--internal` bridge locally) with zero app secrets, mTLS one-shot claim auth, safe `/workspace/inputs/` and `/workspace/outputs/` sync, and automatic artifact promotion.

---

## 2. Architecture Overview

Workbench splits strictly into a **Control Plane** (`workbench` namespace) and an **Untrusted Execution Plane** (`workbench-sandboxes` namespace). Multi-turn agent orchestration, `SKILL.md` loading, MCP calls, and HITL approvals run exclusively in `workbench-api`; sandboxes run only a minimal zero-credential `sandbox-runner` HTTP daemon on `:8088`.

```mermaid
flowchart LR
    subgraph Client["Employee Browser"]
        Browser["Workbench Web SPA (Search, Rooms, Skills, MCP)"]
    end

    subgraph IdentityStorage["Identity & Object Storage"]
        Okta["Okta Custom Auth Server (OIDC + JWT)"]
        S3["Nutanix Objects S3 / MinIO (SigV4 Path-Style)"]
    end

    subgraph ControlPlane["Control Plane (Namespace: workbench)"]
        Web["workbench-web (Nginx :8080 / Local :8081)"]
        API["workbench-api (FastAPI BFF + SSE Orchestrator :8001)"]
        Worker["workbench-worker (PDF/Image/Qdrant/Reaper/GC)"]
        PG["PostgreSQL 16 (workbench DB + PgBouncer)"]
        Qdrant["Qdrant (workbench_room_artifacts)"]
    end

    subgraph ExecutionPlane["Untrusted Execution Plane (Namespace: workbench-sandboxes)"]
        Runner["sandbox-runner (Zero Egress, Zero Secrets, mTLS :8088)"]
    end

    subgraph Upstream["Existing Internal Services"]
        TH["Tracehound (/v1/search, /v1/documents, /mcp)"]
        LLM["vLLM / Gemini Cluster (LLM + Embeddings)"]
        MCP["Allowlisted Internal MCPs (*.corp.internal)"]
    end

    Browser -->|"HTTPS + __Host-wb_session + X-CSRF-Token"| Web --> API
    Browser <-->|"OIDC Auth Code + PKCE"| Okta
    Browser <-->|"Direct Presigned PUT/GET (PDF, Images)"| S3

    API --> Okta
    API --> PG
    API --> Qdrant
    API --> S3
    API --> LLM
    API -->|"Okta JWT Forwarded"| TH
    API -->|"SSRF-Pinned httpx2"| MCP
    API -->|"mTLS One-Shot Claim + Exec + File Sync"| Runner

    Worker --> PG
    Worker --> S3
    Worker --> Qdrant
    Worker -.->|"60s Sandbox Reaper"| Runner
```

### Component Breakdown

- **`workbench-web`**: Unprivileged Nginx (`:8080`, mapped to `:8081` in Compose) serving the React 18 SPA with strict CSP headers and unbuffered `proxy_read_timeout 600s` SSE forwarding for `/v1/chats/` and `/v1/answer`.
- **`workbench-api`**: Stateless FastAPI BFF (`:8001`) handling Okta OIDC sessions, RBAC, Tracehound search proxy (`/v1/search`, `/v1/documents/{parent_doc_id:path}`, `/v1/sources`, `/v1/feedback`, `/v1/answer`), Rooms/Artifacts/Skills/MCP APIs, SSE agent loop, and Tracehound `/mcp` client. Connects to PostgreSQL via PgBouncer transaction pooling (`WORKBENCH_PG_API_DSN`, `prepare_threshold=None`).
- **`workbench-worker`**: Background worker consuming PostgreSQL `artifact_processing_jobs` via `FOR UPDATE SKIP LOCKED` for PDF text extraction, Pillow thumbnail generation, Qdrant `workbench_room_artifacts` indexing/vector deletion, 60-second sandbox reaping, and 30-day soft-delete GC. Connects directly to PostgreSQL (`WORKBENCH_PG_WORKER_DSN`) for session-level advisory locks.
- **Persistence**: Dedicated PostgreSQL 16 `workbench` database (isolated from Tracehound's `tracehound` DB), Qdrant collection `workbench_room_artifacts` (`768d` `int8` dense + FastEmbed BM25 sparse with `room_id` tenant payload index), and Nutanix Objects S3 (MinIO locally).
- **`workbench-sandboxes` / `sandbox-runner`**: Ephemeral non-root (UID `10001`) execution containers/pods with `readOnlyRootFilesystem: true`, default-deny egress, zero credentials, and mTLS + in-memory claim token auth on `:8088`.

---

## 3. Directory & Package Layout

```text
workbench/
├── pyproject.toml                         # hatchling package, Python >=3.10, [s3|media|k8s|full|dev] extras
├── Dockerfile                             # Multi-stage: workbench-api, workbench-worker, workbench-web, sandbox-runner
├── README.md                              # This guide
├── docs/
│   └── TRD.md                             # Implementation-ready Architecture & Technical Requirements Document
├── config/
│   ├── workbench.yaml                     # Local/dev defaults (${VAR:-default} interpolation)
│   └── production/workbench.yaml          # Production K8s template (Okta, Nutanix S3, gVisor, MCP allowlist)
├── src/workbench/
│   ├── cli.py                             # Typer CLI: migrate, serve-api, run-worker, gc, rekey
│   ├── core/                              # config.py, models.py, errors.py, crypto.py, observability.py, rbac.py
│   ├── auth/                              # okta_bff.py, session_store.py, csrf.py, dependencies.py
│   ├── storage/                           # postgres.py, schema.py, blob_store.py, room_vector_store.py
│   ├── media/                             # pdf_extractor.py, image_processor.py, text_indexer.py, validators.py, worker.py, gc.py
│   ├── agent/                             # llm_client.py, orchestrator.py, skills.py, mcp_client.py, ssrf.py, tools.py
│   ├── sandbox/                           # protocol.py, factory.py, runner_client.py, workspace_sync.py,
│   │                                      # k8s_agent_sandbox.py, k8s_pod.py, docker_local.py, reaper.py
│   └── api/                               # app.py + routers: auth, search_proxy, rooms, chats, artifacts,
│                                          # skills, mcp_servers, admin
├── sandbox-image/                         # Hardened UID 10001 runner image (Dockerfile, entrypoint.sh, runner.py, requirements.txt)
├── web/                                   # React 18 + TypeScript 5 + Vite 5 + Tailwind 3 SPA + nginx.conf
└── tests/                                 # Unit & integration pytest suite (116 tests)

deploy/
├── docker-compose/
│   └── docker-compose.workbench.yml       # Local dev overlay (adds Workbench stack + MinIO + docker-socket-proxy)
└── helm/
    └── tracehound-workbench/              # Production Kubernetes Helm chart (API, Worker, Web, Sandboxes, NetPol, HPA, PDB)
```

---

## 4. Quick Start (Local Development)

### Option A: Docker Compose Overlay (Recommended)

Overlay `docker-compose.workbench.yml` onto the core Tracehound stack from the repository root:

```bash
docker compose \
  -f deploy/docker-compose/docker-compose.yml \
  -f deploy/docker-compose/docker-compose.workbench.yml \
  up -d --build
```

To enable local sandboxed code execution, also build the sandbox runner image once:

```bash
docker compose \
  -f deploy/docker-compose/docker-compose.yml \
  -f deploy/docker-compose/docker-compose.workbench.yml \
  --profile sandbox-build build sandbox-runner-image
```

#### Local Endpoints & Ports

| Service | URL / Port | Notes |
| --- | --- | --- |
| **Workbench Web SPA** | `http://localhost:8081` | Unprivileged Nginx (`:8080` internal), `/nginx-health` |
| **Workbench API** | `http://localhost:8001` | FastAPI BFF, `/health/live`, `/health/ready`, `/metrics`, `/docs` |
| **MinIO S3 API** | `http://localhost:9000` | Dev credentials `minioadmin` / `minioadmin`; `minio-init` creates `workbench-artifacts`, CORS, and 24h `pending/` expiry |
| **MinIO Console** | `http://localhost:9001` | Web UI for inspecting uploaded artifacts |
| **Tracehound Web / API** | `http://localhost:8080` / `http://localhost:8000` | Core search stack from `docker-compose.yml` |

#### Local Docker Sandbox Isolation

- **`docker-socket-proxy`**: `workbench-api` and `workbench-worker` **never** mount `/var/run/docker.sock` directly. All Docker sandbox calls route through `http://docker-socket-proxy:2375` on an internal bridge with only `CONTAINERS=1`, `NETWORKS=1`, and `POST=1` enabled (exec, volumes, images, build, secrets, and system APIs are disabled).
- **`workbench-sandbox-internal`**: Ephemeral sandbox containers attach to this `internal: true` Docker bridge, blocking all internet and LAN egress while allowing `workbench-api` to reach `sandbox-runner` on `:8088`.

### Option B: Running Backend API, Worker, and Frontend SPA Locally

Run the Python services and Vite dev server directly on your host (assuming local PostgreSQL, Qdrant, MinIO/S3, and Tracehound are reachable):

```bash
# 1. Install Workbench with S3 (boto3), PDF (pypdf), K8s, and dev dependencies
uv pip install -e "workbench[full,dev]"

# 2. Point to config and override local host endpoints as needed
export WORKBENCH_CONFIG_PATH=workbench/config/workbench.yaml
export WORKBENCH_PUBLIC_ORIGIN=http://localhost:5174
export WORKBENCH_PG_API_DSN=postgresql://workbench:workbench@localhost:5432/workbench
export WORKBENCH_PG_WORKER_DSN=postgresql://workbench:workbench@localhost:5432/workbench
export WORKBENCH_QDRANT_URL=http://localhost:6333
export WORKBENCH_S3_ENDPOINT=http://localhost:9000
export WORKBENCH_S3_PUBLIC_ENDPOINT=http://localhost:9000
export TRACEHOUND_BASE_URL=http://localhost:8000
export TRACEHOUND_MCP_URL=http://localhost:8000/mcp

# 3. Bootstrap Postgres schema, Qdrant collection, and built-in Tracehound MCP
workbench migrate

# 4. Start the API server (listens on 0.0.0.0:8001 by default)
workbench serve-api --reload
```

In separate terminals:

```bash
# 5. Start the async media/indexing/reaper/GC worker
workbench run-worker

# 6. Start the React + Vite frontend dev server (http://localhost:5174, proxies /v1 & /health -> :8001)
cd workbench/web
npm install
npm run dev
```

> [!NOTE]
> Setting `WORKBENCH_PUBLIC_ORIGIN=http://localhost:5174` is required when developing against the Vite dev server so CSRF `Origin` validation accepts requests from `:5174`.

---

## 5. CLI Reference & Configuration

### `workbench` CLI Commands

All commands accept `--config <path>` (a YAML file or directory containing `workbench.yaml`). When omitted, Workbench checks `WORKBENCH_CONFIG_PATH`, `WORKBENCH_CONFIG_DIR`, `config/workbench.yaml`, and `workbench/config/workbench.yaml` in order.

| Command | Options | Description |
| --- | --- | --- |
| `workbench migrate` | `--config PATH`, `--skip-qdrant` | Applies idempotent PostgreSQL DDL, verifies the embedding model fingerprint in `system_metadata`, bootstraps Qdrant `workbench_room_artifacts`, and seeds the built-in Tracehound org-catalog MCP server. Used as a Kubernetes `initContainer`. |
| `workbench serve-api` | `--host HOST`, `--port PORT`, `--reload`, `--config PATH` | Validates production guardrails and runs the FastAPI BFF, Search proxy, Rooms/Artifacts/Skills/MCP REST API, and SSE agent orchestrator (`0.0.0.0:8001` by default). |
| `workbench run-worker` | `--once`, `--config PATH` | Validates production guardrails and runs the async media/indexing worker (`SKIP LOCKED`), 60s sandbox session reaper, expired-upload reservation reaper, and 30-day soft-delete GC loop. Use `--once` for a single pass. |
| `workbench gc` | `--once` (default `true`), `--config PATH` | Runs a single 30-day soft-delete garbage collection pass in strict `S3 -> Qdrant -> Postgres` order plus pending upload cleanup. Use `run-worker` for continuous GC. |
| `workbench rekey` | `--target-key-id KID` (required), `--batch-size 200`, `--config PATH` | Performs zero-downtime batch AES-256-GCM re-encryption of `user_sessions`, `user_mcp_credentials`, `oidc_auth_states`, and `sandbox_sessions` to a new key ID present in `encryption.keys`. |

### Configuration & Key Environment Variables

Configuration is loaded from [workbench/config/workbench.yaml](config/workbench.yaml) (dev defaults) or [workbench/config/production/workbench.yaml](config/production/workbench.yaml) (K8s production template) with `${VAR:-default}` interpolation:

| Section | Key Environment Variables | Notes |
| --- | --- | --- |
| **`app`** | `WORKBENCH_ENV`, `WORKBENCH_PUBLIC_ORIGIN`, `WORKBENCH_LOG_LEVEL` | `WORKBENCH_ENV` is `development`, `staging`, or `production`. `WORKBENCH_PUBLIC_ORIGIN` is enforced by CORS and CSRF `Origin` checks. |
| **`auth`** | `WORKBENCH_AUTH_MODE`, `WORKBENCH_COOKIE_SECURE`, `WORKBENCH_COOKIE_NAME`, `OKTA_ISSUER`, `OKTA_CLIENT_ID`, `OKTA_CLIENT_SECRET`, `OKTA_REDIRECT_URI`, `OKTA_AUDIENCE`, `WORKBENCH_CA_BUNDLE` | `okta_bff` (production) or `none` (dev-only fallback; blocked in prod). Production uses `__Host-wb_session` with `cookie_secure: true` and an Okta Custom Authorization Server shared with Tracehound. |
| **`encryption`** | `WORKBENCH_ENCRYPTION_KEY_ID`, `WORKBENCH_ENCRYPTION_KEY` | Versioned AES-256-GCM keyring (`encryption.keys`). Active key must be a 32-byte base64-encoded secret in production (dev/default keys fail startup). |
| **`postgres`** | `WORKBENCH_PG_API_DSN`, `WORKBENCH_PG_WORKER_DSN` | Split DSNs: `WORKBENCH_PG_API_DSN` targets PgBouncer transaction pooling (`prepare_threshold=None`); `WORKBENCH_PG_WORKER_DSN` targets PostgreSQL directly for session-level `pg_try_advisory_lock` and migrations. |
| **`qdrant`** | `WORKBENCH_QDRANT_URL`, `WORKBENCH_QDRANT_API_KEY` | Dedicated collection `workbench_room_artifacts` (`768d` `int8` dense + FastEmbed BM25 sparse, `room_id` tenant index). |
| **`storage`** | `WORKBENCH_S3_ENDPOINT`, `WORKBENCH_S3_PUBLIC_ENDPOINT`, `WORKBENCH_S3_BUCKET`, `WORKBENCH_S3_REGION`, `WORKBENCH_S3_ACCESS_KEY`, `WORKBENCH_S3_SECRET_KEY` | Nutanix Objects S3 (or MinIO locally) with SigV4 path-style addressing (`addressing_style: path`), 2 GiB default room quota, 50 versions/artifact cap, and 30-day soft-delete retention. |
| **`tracehound`** | `TRACEHOUND_BASE_URL`, `TRACEHOUND_MCP_URL`, `TRACEHOUND_AUTH_MODE`, `TRACEHOUND_API_KEY` | `TRACEHOUND_AUTH_MODE`: `okta_passthrough` (prod default), `api_key`, or `none` (local Compose dev). |
| **`models`** | `WORKBENCH_EMBED_PROVIDER`, `WORKBENCH_EMBED_BASE_URL`, `WORKBENCH_EMBED_API_KEY`, `WORKBENCH_EMBED_MODEL`, `WORKBENCH_LLM_PROVIDER`, `WORKBENCH_LLM_BASE_URL`, `WORKBENCH_LLM_API_KEY`, `WORKBENCH_LLM_MODEL` | Supports `openai_compatible` (on-prem vLLM) and `gemini_ai_studio` for both embeddings (`768d`) and multi-turn tool-calling/vision LLMs. |
| **`mcp`** | `WORKBENCH_MCP_REQUIRE_HTTPS` (plus YAML `allowed_domains`, `allowed_ports`, `blocked_cidrs`, `allow_unauthenticated_custom`) | Production requires HTTPS (`true`), explicit `allowed_domains` (e.g. `["*.corp.internal"]`), port `443`, and `blocked_cidrs` covering metadata and K8s Pod/Service subnets. |
| **`sandbox`** | `WORKBENCH_SANDBOX_ENABLED`, `WORKBENCH_SANDBOX_BACKEND`, `WORKBENCH_DOCKER_HOST`, `WORKBENCH_SANDBOX_CLIENT_CERT`, `WORKBENCH_SANDBOX_CLIENT_KEY`, `WORKBENCH_SANDBOX_CA_BUNDLE` | Backends: `k8s_agent_sandbox` (prod primary, `gvisor`/`kata` warm pool), `k8s_pod` (CRD-free K8s fallback), or `docker` (local dev only; blocked in prod unless `allow_docker_in_prod: true`). |

> [!IMPORTANT]
> When `WORKBENCH_ENV=production`, `validate_production_readiness()` fails fast on startup if `auth.mode == "none"`, `cookie_secure == false`, encryption keys are missing/dev-default, `sandbox.backend == "docker"` (without explicit opt-in), `mcp.require_https == false`, `mcp.allowed_domains` is empty, `allowed_origins` contains `*`, or `storage.backend != "s3"`.

---

## 6. Development & Verification Commands

Run all checks from the repository root (using the project's virtual environment where `workbench[full,dev]` is installed):

```bash
# Backend unit & integration tests (116 tests)
pytest workbench/tests -q

# Backend lint (ruff, configured in workbench/pyproject.toml)
ruff check --config workbench/pyproject.toml workbench/src workbench/tests

# Backend static type check (mypy strict defs)
mypy --config-file workbench/pyproject.toml workbench/src/workbench
```

Frontend verification (`workbench/web/`, requires Node 22+):

```bash
cd workbench/web
npm run typecheck    # tsc --noEmit
npm test             # vitest run (15 tests)
npm run build        # tsc --noEmit && vite build
```

> [!WARNING]
> **Monorepo Invariance Rule**: When developing Tracehound Workbench, keep existing Tracehound paths (`README.md`, `docs/`, `src/tracehound/`, `web/`, `config/`, `deploy/docker-compose/docker-compose.yml`, `deploy/helm/tracehound/`, `tests/`) untouched so App 1 builds, tests, and production deployments remain unaffected.

---

## 7. Security Posture Highlights

Workbench enforces the following non-negotiable security invariants across API, worker, frontend, and sandbox layers:

- **Okta OIDC BFF + Dual CSRF Defense**: Authorization Code + PKCE runs exclusively server-side so browser JS never holds OAuth tokens. Sessions use `__Host-wb_session` (`HttpOnly`, `Secure`, `SameSite=Lax`, SHA-256 hashed in Postgres) with non-blocking DB-leased multi-replica Okta token refresh. Every mutating request enforces strict `Origin`/`Referer` equality against `app.public_origin` plus constant-time `X-CSRF-Token` verification.
- **AES-256-GCM Envelope Encryption with Row-Bound AAD**: `user_sessions`, `user_mcp_credentials`, `oidc_auth_states`, and `sandbox_sessions` secrets are encrypted at rest with 12-byte CSPRNG nonces and row-specific AAD (preventing cross-row ciphertext swapping), backed by a multi-key keyring and `workbench rekey`.
- **Multi-Tenant RBAC & `404` Anti-Enumeration**: Resource ownership keys on immutable Okta `sub` (never email); group grants are capped at `editor`/`viewer` (never `owner`). Unauthorized room or child resource lookups return `404 NOT_FOUND` (never `403`). Chats, HITL approvals, MCP credentials, and sandbox sessions are strictly isolated per user.
- **Byte-0 CSP Sandboxing for HTML/SVG & Safe Media Processing**: HTML and SVG artifacts are never served inline from S3 or the Workbench origin. Previews are returned as JSON (`nosniff`) and rendered inside `<iframe srcDoc>` with `<!doctype html>`, `<meta charset="utf-8">`, and a strict `<meta http-equiv="Content-Security-Policy">` emitted at byte 0 before any untrusted markup (stripping attacker CSP/`<base>` tags), using `sandbox=""` by default and opt-in `sandbox="allow-scripts"` only (never `allow-same-origin`, `allow-forms`, `allow-popups`, or `allow-top-navigation`). Two-step presigned uploads enforce atomic quota reservation, `HeadObject` size verification, and magic-byte sniffing; PDFs run `pypdf` in a resource-limited subprocess and render in `pdf.js` with scripting/eval disabled; images strip EXIF and enforce Pillow decompression-bomb caps.
- **IP-Pinned `httpx2` MCP SSRF Guard, Per-User Secrets & HITL Approvals**: `stdio` MCP transport is forbidden. `SSRFGuardedTransport` validates HTTPS/allowlisted domains/ports, resolves DNS once, blocks loopback/link-local/metadata/`blocked_cidrs`, disables redirects, and connects TCP directly to the validated IP while preserving `Host` and TLS SNI. `okta_passthrough` is restricted strictly to org-catalog MCPs; custom MCPs use per-user encrypted `user_secret` (never shared across room members) and always require DB-backed, multi-replica-safe HITL approval bound to `arguments_sha256`.
- **Zero-Credential mTLS One-Shot-Claim Sandboxes**: Okta JWTs, S3 keys, LLM API keys, and MCP credentials never enter sandbox pods or containers. Sandboxes run non-root UID `10001` with `readOnlyRootFilesystem: true`, `capabilities.drop: [ALL]`, `automountServiceAccountToken: false`, `enableServiceLinks: false`, and default-deny egress (`NetworkPolicy` `egress: []`). Control-plane access requires mTLS plus a one-shot `POST /v1/claim` injecting a 256-bit in-memory `session_token` (subsequent claims return `409`). Workspace sync enforces `O_NOFOLLOW` + `S_ISREG` checks, and every sandbox is destroyed on release (never returned to the warm pool).

---

## 8. Production Deployment & Further Reading

- **[workbench/docs/TRD.md](docs/TRD.md)**: Full Architecture & Technical Requirements Document (API contracts, PostgreSQL DDL, SSE wire protocol, Python module protocols, and security design).
- **[deploy/helm/tracehound-workbench/README.md](../deploy/helm/tracehound-workbench/README.md)**: Production Kubernetes Helm chart setup (Okta Custom Auth Server, PostgreSQL 16 + PgBouncer, Nutanix Objects S3 CORS/lifecycle, corporate CA & sandbox mTLS PKI, gVisor/Kata `SandboxWarmPool`, namespace-scoped RBAC, and `workbench rekey`).
- **[docs/TRD.md](../docs/TRD.md)**: Tracehound Enterprise Hybrid Search & MCP Backend TRD.
