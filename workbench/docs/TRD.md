# Architecture & Technical Requirements Document: Tracehound Workbench

> [!NOTE]
> **Status:** Implementation-Ready Technical Contract (v1.0).  
> **Companion System:** [docs/TRD.md](../../docs/TRD.md) (Tracehound Enterprise Hybrid Search & MCP Backend).  
> **Invariance Rule:** Existing Tracehound paths (`src/tracehound/`, `web/`, `config/`, `deploy/helm/tracehound/`, `tests/`) remain **untouched** so existing builds, CI, and production deployments continue with zero disruption.

---

## 1. Executive Summary & Architectural Decisions

**Tracehound Workbench** is a second, independently deployable application living inside the Tracehound monorepo (`workbench/`). It provides 5,000+ employees with a unified, Okta-authenticated AI workspace while keeping **Tracehound** strictly focused as a fast (`< 200ms` p95), low-blast-radius enterprise hybrid search engine and MCP knowledge server.

### Locked v1 Decisions (Non-Negotiable for Parallel Implementation)
1. **Agent Harness Placement — Option A Only (Control-Plane Orchestrator + Thin Sandbox Runner):** Multi-turn agent orchestration, `SKILL.md` progressive disclosure, MCP calls, and HITL approvals run inside `workbench-api`. Sandboxes run only a minimal, zero-credential `sandbox-runner` daemon. *(Option B: Pi/Hermes-in-sandbox is explicitly deferred to v2.)*
2. **Artifact Media Scope — Text/Code/HTML/SVG/PDF/Images:** Plain text, Markdown, code, JSON, CSV, logs, sandboxed HTML/SVG, PDFs (page-level text extraction + room-scoped hybrid search), and raster images (PNG/JPEG/WebP/GIF thumbnails + lightbox + multimodal attachments). *(Video processing is explicitly deferred to v2.)*
3. **Zero-Credential Execution Boundary:** Okta JWTs, Nutanix Objects S3 keys, vLLM/Gemini API keys, and internal MCP credentials **never** enter sandbox pods or containers.
4. **Database & Deployment Parity:** Dedicated Workbench PostgreSQL 16 database (`workbench`), Qdrant collection (`workbench_room_artifacts`), and Nutanix Objects S3 (MinIO in Docker Compose for 100% S3 presigned API parity).

### Tracehound vs. Tracehound Workbench

| Dimension | Tracehound (Search Backend) | Tracehound Workbench (New App) |
| --- | --- | --- |
| **Primary Role** | `< 200ms` enterprise hybrid search, incremental connectors, Streamable HTTP `/mcp` | Projects/Rooms, multi-turn agents, Nutanix S3 artifacts, Skills, custom MCPs, code sandboxes |
| **Security Posture** | Holds high-privilege ingestion secrets (Jira/KB/Slack/Qdrant write); tight egress `NetworkPolicy` | Accepts untrusted employee uploads, runs LLM-generated code in sandboxes, calls allowlisted internal MCPs |
| **Integration** | Exposes `/v1/search`, `/v1/documents`, `/v1/sources`, `/v1/feedback`, `/v1/answer`, `/mcp` | Consumes Tracehound as a **built-in org-catalog MCP server** + Search API backend (forwarding user Okta JWT) |
| **Scaling Profile** | Stateless short-lived requests | Long-lived SSE agent turns, async PDF/image/GC workers, K8s sandbox warm pools |

### Target Specifications (v1)

| Parameter | Target Specification |
| --- | --- |
| **Target Scale** | 5,000+ employees; horizontally scaled stateless `workbench-api` + `workbench-worker` |
| **Auth** | Direct Okta OIDC Auth Code + PKCE via BFF (`__Host-wb_session` cookie + CSRF token); `auth.mode: none` dev-only fallback |
| **State Store** | PostgreSQL 16 (`psycopg` v3 `AsyncConnectionPool`, `prepare_threshold=None` for PgBouncer transaction pooling) |
| **Object Store** | Nutanix Objects S3 (SigV4, path-style, corporate CA) / MinIO in Docker Compose |
| **Room Vector Store** | Qdrant `v1.12.5` (`workbench_room_artifacts`: `768d` `int8` dense + FastEmbed BM25 sparse, `room_id` tenant index) |
| **LLM & Embeddings** | Swappable `openai_compatible` (vLLM) + `gemini_ai_studio` (multi-turn tool-calling + vision) |
| **MCP Client** | Official `mcp>=2.0.0,<3.0.0` (`streamable_http_client` + `httpx2` SSRF-pinned transport) |
| **Code Sandbox** | Pluggable `SandboxManager`: `k8s_agent_sandbox` (gVisor/Kata warm pool, `< 1s` claim), `k8s_pod` fallback, `docker` local dev |
| **Frontend SPA** | React 18 + TypeScript 5 + Vite 5 + Tailwind 3 (matching Tracehound `web/` design system), unprivileged Nginx `:8080` |

---

## 2. High-Level System Architecture & Monorepo Layout

### 2.1 System Architecture

```mermaid
flowchart LR
    subgraph Client["Employee Browser (Corporate VPN)"]
        Browser["Workbench Web SPA (Search + Rooms + Skills/MCP)"]
    end

    subgraph Identity["Identity & Object Storage"]
        Okta["Okta Custom Auth Server (OIDC + JWT)"]
        Nutanix["Nutanix Objects S3 / MinIO (Path-Style + CORS + Corp CA)"]
    end

    subgraph WorkbenchCP["Workbench Control Plane (K8s Namespace: workbench)"]
        WBWeb["workbench-web (Nginx :8080 SPA)"]
        WBAPI["workbench-api (FastAPI BFF + Agent Loop + MCP Client)"]
        WBWorker["workbench-worker (PDF/Image/Qdrant/Reaper/GC)"]
        WBPG["PostgreSQL 16 (workbench DB + PgBouncer)"]
        WBQdrant["Qdrant (workbench_room_artifacts)"]
    end

    subgraph SandboxPlane["Untrusted Execution Plane (Namespace: workbench-sandboxes)"]
        WarmPool["SandboxWarmPool (gVisor / Kata on Tainted Nodes)"]
        SandboxPod["Ephemeral Sandbox Pod (Zero Egress, Zero Secrets, mTLS :8088)"]
    end

    subgraph Upstream["Existing Internal Services"]
        Tracehound["Tracehound Search API & /mcp"]
        vLLM["External vLLM / Gemini Cluster"]
        InternalMCP["Approved Internal MCP Servers (*.corp.internal)"]
    end

    Browser -->|"HTTPS + __Host-wb_session + X-CSRF-Token"| WBWeb --> WBAPI
    Browser <-->|"OIDC Auth Code + PKCE"| Okta
    Browser <-->|"Direct Presigned PUT/GET (PDF, Images)"| Nutanix

    WBAPI --> Okta
    WBAPI --> WBPG
    WBAPI --> WBQdrant
    WBAPI --> Nutanix
    WBAPI --> vLLM
    WBAPI -->|"Okta JWT Forwarded"| Tracehound
    WBAPI -->|"SSRF-Pinned httpx2 + Allowlist"| InternalMCP
    WBAPI -->|"mTLS Claim + Exec RPC + File Sync"| SandboxPod
    WarmPool -.->|"Pre-warmed"| SandboxPod

    WBWorker --> WBPG
    WBWorker --> Nutanix
    WBWorker --> WBQdrant
```

### 2.2 Monorepo Structure & Runtime Entrypoints

```text
Tracehound/
├── src/tracehound/                         # App 1: Search + MCP Server (UNTOUCHED)
├── web/                                    # App 1: Standalone Search/Admin SPA (UNTOUCHED)
├── config/                                 # App 1 configs (UNTOUCHED)
├── workbench/                              # App 2: Tracehound Workbench (independent package)
│   ├── pyproject.toml                      # hatchling, Python >=3.10, ruff/mypy/pytest parity
│   ├── Dockerfile                          # Multi-stage: workbench-api, workbench-worker, workbench-web, sandbox-runner
│   ├── config/
│   │   ├── workbench.yaml                  # Local/dev defaults (${VAR:-default} interpolation)
│   │   └── production/workbench.yaml       # Prod K8s (Okta, Nutanix S3, gVisor SandboxWarmPool, MCP allowlist)
│   ├── src/workbench/
│   │   ├── cli.py                          # Typer CLI: serve-api, run-worker, migrate, rekey, gc
│   │   ├── core/                           # config.py, models.py, errors.py, crypto.py, observability.py, rbac.py
│   │   ├── auth/                           # okta_bff.py, session_store.py, csrf.py, dependencies.py
│   │   ├── storage/                        # postgres.py, schema.py, blob_store.py, room_vector_store.py
│   │   ├── media/                          # pdf_extractor.py, image_processor.py, worker.py, gc.py
│   │   ├── agent/                          # llm_client.py, orchestrator.py, skills.py, mcp_client.py, ssrf.py, tools.py
│   │   ├── sandbox/                        # protocol.py, runner_client.py, k8s_agent_sandbox.py, k8s_pod.py, docker_local.py
│   │   └── api/                            # app.py + routers: auth, search_proxy, rooms, chats, artifacts, skills, mcp_servers, admin
│   ├── sandbox-image/
│   │   ├── Dockerfile                      # Hardened non-root UID 10001 image (Python, Node, matplotlib/pandas + runner)
│   │   └── runner/                         # Thin sandbox-runner HTTP daemon (:8088, mTLS + ephemeral claim token)
│   ├── web/                                # React 18 + TS 5 + Vite 5 + Tailwind 3 + Nginx config
│   └── tests/                              # Unit & integration test suite (pytest-asyncio)
├── deploy/
│   ├── docker-compose/
│   │   ├── docker-compose.yml              # Existing Tracehound stack (UNTOUCHED)
│   │   └── docker-compose.workbench.yml    # Overlay: workbench-api, workbench-worker, workbench-web, workbench-postgres, minio, minio-init, docker-socket-proxy
│   └── helm/
│       ├── tracehound/                     # Existing Search Helm chart (UNTOUCHED)
│       └── tracehound-workbench/           # New Workbench Helm chart (API, Worker, Web, SandboxTemplate/WarmPool, NetworkPolicy, HPA, PDB, ServiceMonitor)
└── .gitignore                              # Add workbench/.venv/, workbench/web/node_modules/, workbench/web/dist/, workbench/web/.vite/
```

### 2.3 CLI Entrypoints (`workbench`)
Matching `tracehound`'s `typer` CLI conventions:
- `workbench serve-api` — Runs FastAPI BFF, Search proxy, Rooms/Artifacts/Skills/MCP REST API, and SSE Agent Orchestrator.
- `workbench run-worker` — Runs async job worker (PDF extraction, image thumbnails, Qdrant indexing/vector deletion), 60s sandbox session reaper, expired-upload reservation reaper, and periodic 30-day soft-delete GC.
- `workbench migrate` — Applies idempotent `SCHEMA_SQL` to Workbench Postgres, bootstraps Qdrant `workbench_room_artifacts` collection/payload indexes, verifies embedding fingerprint, and seeds the built-in Tracehound org-catalog MCP server. Used by K8s `initContainer`.
- `workbench rekey --target-key-id <kid>` — Zero-downtime batch re-encryption of `user_sessions`, `user_mcp_credentials`, and `oidc_auth_states` to a new AES-256-GCM key ID.
- `workbench gc --once` — Runs one soft-delete GC pass on demand (for CronJob or operator use).

### 2.4 Reverse Proxy, Nginx & Compose Isolation
- **Postgres Isolation in Compose**: `deploy/docker-compose/docker-compose.yml` only creates database `tracehound`. `docker-compose.workbench.yml` runs a dedicated `workbench-postgres` container (Postgres 16) so Workbench migrations and tables never collide with Tracehound.
- **MinIO Parity in Compose**: `docker-compose.workbench.yml` includes `minio` (`~150 MB` RAM) plus a one-shot `minio-init` container (`mc`) that creates the bucket, applies CORS (`PUT/GET/HEAD`, `ExposeHeaders: ["ETag"]`), and configures a **24-hour S3 lifecycle expiration rule on `pending/`**.
- **Nginx (`workbench/web/nginx.conf.template`)**: Unprivileged `nginx:1.27-alpine` listening on `:8080`, `envsubst` with `API_UPSTREAM`, `/nginx-health`, `client_max_body_size 12m` (supports inline text uploads), `proxy_read_timeout 600s` and `proxy_buffering off` on `/v1/chats/` and `/v1/answer` SSE routes.
- **HTTP Security Headers**:
  - All `/v1/*` API responses match Tracehound: `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and echoed `X-Request-ID`.
  - Top-level SPA (`workbench-web`) sets `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: <S3_PUBLIC_ORIGIN>; connect-src 'self' <S3_PUBLIC_ORIGIN>; frame-src 'self' blob: <S3_PUBLIC_ORIGIN>; frame-ancestors 'none'; base-uri 'self'; form-action 'self'`.
  - Strict CORS on `workbench-api`: `allow_credentials=True` **only** with explicit `app.allowed_origins` (never `*`).

---

## 3. Verified Tracehound Integration Contract

All contracts below are verified directly against `src/tracehound/` (App 1) and must be honored without modifying App 1.

### 3.1 Tracehound REST API Proxy Contract (`src/tracehound/api/app.py`, `core/models.py`)

Workbench exposes a cookie-authenticated Search proxy forwarding the caller's Okta JWT (or configured fallback auth) and propagating `X-Request-ID`:

| Workbench Endpoint | Upstream Tracehound Endpoint | Exact Contract Notes |
| --- | --- | --- |
| `POST /v1/search` | `POST /v1/search` | `SearchRequest(query, source_types?, filters={}, date_from?, date_to?, limit=10 [1..50], group_by_doc=True, group_size=3 [1..10], use_reranker?)` → `SearchResponse(query, took_ms, total_returned, results: list[SearchHitGroup])`. Each group contains `parent_doc_id, source_type, external_id, title, url, updated_at, score, metadata, snippets: list[MatchedSnippet(chunk_index, total_chunks, chunk_type="prose"\|"log", text, score)]`. |
| `GET /v1/documents/{parent_doc_id:path}` | `GET /v1/documents/{parent_doc_id:path}?chunk_index=&window=2` | **Must use FastAPI `:path` converter** and per-segment URL encoding (matching `web/src/api.ts:141-146`), because `parent_doc_id` contains `:` and possibly `/` (e.g., `kb_postgres:KB-4021`). `window` in `0..20`; returns `{"parent_doc_id", "chunks"}` or `404`. |
| `GET /v1/sources` | `GET /v1/sources` | Returns `{"active_collection", "embedding_model", "llm_enabled", "reranker_enabled", "sources": [...]}`. |
| `POST /v1/feedback` | `POST /v1/feedback` | Returns `202`. `FeedbackRequest(query, signal, parent_doc_id?, comment?)`. |
| `POST /v1/answer` | `POST /v1/answer` | Optional single-turn Search-tab summary (`stream=True` SSE emits `data: {"type":"citations"\|"delta"\|"error"\|"done", ...}\n\n`). Returns `503` when Tracehound `llm.enabled=false`; SPA hides card cleanly. |

### 3.2 Okta JWT Forwarding Contract (`src/tracehound/core/auth.py`)
- In `oidc` mode, Tracehound requires `Authorization: Bearer <jwt>` where `token.count(".") == 2` (opaque Okta tokens are rejected), verified via `PyJWKClient` (`RS256`/`ES256`, required `exp`, optional `aud`/`iss`, principals from `groups` claim).
- **Production Okta Requirement**: Workbench and Tracehound must share an **Okta Custom Authorization Server** configured to issue **JWT access tokens** containing the `groups` claim and matching Tracehound's `oidc_issuer` and `oidc_audience`.
- **Configurable Upstream Auth**: `tracehound.auth_mode` supports `okta_passthrough` (prod default), `api_key` (staging/service-key fallback), and `none` (local Compose dev when Tracehound runs with `auth.mode: none`).

### 3.3 Built-in Tracehound MCP Contract (`src/tracehound/mcp/server.py`)
- **Transport**: Streamable HTTP mounted at `{tracehound.base_url}/mcp` (`stateless_http=True`, bare `/mcp` normalized server-side without 307 redirect, validates `Authorization` header).
- **SDK Compatibility (`mcp>=2.0.0,<3.0.0`)**: `mcp.client.streamable_http.streamable_http_client(url, *, http_client: httpx2.AsyncClient | None = None, ...)` requires **`httpx2.AsyncClient`** (not `httpx.AsyncClient`). All MCP client and SSRF transport code must target `httpx2`.
- **Exposed Tools & Resource**: `search_knowledge`, `get_document_context`, `ask_knowledge`, `list_sources`; resource `tracehound://documents/{parent_doc_id}`.
- **Tool Auto-Approval Fix**: Tracehound's `@mcp.tool()` registrations do **not** emit `readOnlyHint: true`. Therefore, `workbench migrate` seeds the built-in Tracehound org-catalog row with an explicit `tool_policy`:
  ```json
  {
    "auto_approve_tools": ["search_knowledge", "get_document_context", "ask_knowledge", "list_sources"],
    "trust_readonly_hint": false
  }
  ```
- **Kubernetes Cross-Namespace Egress**: `deploy/helm/tracehound/templates/networkpolicy.yaml` restricts Tracehound API ingress to `ingress-nginx`, monitoring, and intra-release pods. Production deployments must either add a namespace-selector ingress rule for `workbench-api` in Tracehound's Helm values or route `workbench-api → tracehound` via the internal ingress gateway.

---

## 4. Authentication, BFF Security & Multi-Tenant RBAC

### 4.1 Okta OIDC Auth Code + PKCE BFF Flow
Because Workbench renders user-created HTML artifacts and connects to internal MCPs, browser JavaScript **never** holds OAuth tokens.

1. **`GET /v1/auth/login?return_to=/rooms`**:
   - Validates `return_to` strictly against `^/(?![/\\])` (defaults to `/`).
   - Generates cryptographically random `state` (32B), `nonce` (32B), and PKCE `code_verifier` (64B, S256 challenge).
   - Stores `state_hash = SHA-256(state)`, `nonce`, AES-256-GCM encrypted `code_verifier`, `return_to`, and `expires_at = now() + 10m` in Postgres `oidc_auth_states`.
   - Redirects to Okta `/authorize` (`response_type=code`, `scope=openid profile email offline_access groups`, `code_challenge`, `code_challenge_method=S256`, `state`, `nonce`).
2. **`GET /v1/auth/callback?code=...&state=...`**:
   - Atomically consumes state: `DELETE FROM oidc_auth_states WHERE state_hash = $1 AND expires_at > now() RETURNING *` (single-use, multi-replica safe).
   - Exchanges authorization code + PKCE verifier server-side with Okta `/token`.
   - Verifies ID token signature via Okta JWKS (`PyJWKClient`, corporate CA bundle), `iss`, `aud`, `exp`, `nonce` (exact match), and `at_hash` (if present). Verifies access token JWT claims (`sub`, `exp`, `groups`).
   - Upserts non-authoritative display profile in `user_profiles (subject, email, display_name, last_seen_at)`.
   - Creates a `user_sessions` row storing:
     - `token_hash = SHA-256(session_token)` (raw 256-bit token is never stored in Postgres),
     - `csrf_token` (random 256-bit secret bound to the session),
     - `groups_snapshot JSONB` (authoritative group snapshot for RBAC, refreshed on every Okta token refresh),
     - AES-256-GCM encrypted `{access_token, refresh_token, id_token}` with `key_id` and AAD `session:{session_id}:{user_subject}`,
     - `access_token_expires_at`, `idle_expires_at` (`now() + 12h` sliding), `absolute_expires_at` (`now() + 7d` hard max).
   - Sets cookies:
     - Session cookie: `__Host-wb_session=<session_token>; HttpOnly; Secure; SameSite=Lax; Path=/` in HTTPS prod (`wb_session` when `cookie_secure: false` in local HTTP dev). No `Domain` attribute.
     - CSRF helper cookie: `wb_csrf=<csrf_token>; Secure; SameSite=Lax; Path=/` (non-HttpOnly so SPA can read it, also returned by `GET /v1/auth/me`).
   - Redirects `302` to validated `return_to`.
3. **Logout & Revocation**:
   - `POST /v1/auth/logout` (CSRF-protected): sets `revoked_at = now()` on current session, triggers best-effort Okta `/revoke` on refresh token, terminates active `sandbox_sessions` owned by the session, clears cookies.
   - `POST /v1/auth/logout-all` (CSRF-protected): revokes all active sessions and terminates all active sandboxes for `caller.subject`.

### 4.2 CSRF Protection Contract
`SameSite=Lax` alone does not defend against sibling subdomains on `*.corp.internal`. Every state-changing endpoint (`POST`, `PUT`, `PATCH`, `DELETE`) — including `/v1/auth/logout`, `/v1/chats/{id}/turns`, and HITL approvals — **must** enforce both:
1. **`Origin` / `Referer` validation**: Reject request with `403 CSRF_ORIGIN_MISMATCH` if `Origin` (or `Referer` origin fallback) does not strictly equal `app.public_origin`.
2. **Synchronizer Token Verification**: Require `X-CSRF-Token` header and verify via `hmac.compare_digest(header_val, session.csrf_token)`. Return `403 CSRF_TOKEN_INVALID` on mismatch.
3. **Zero state-changing `GET` endpoints**: `GET /v1/auth/login` and `/v1/auth/callback` are strictly OIDC browser redirects; all mutations require non-`GET` methods.

### 4.3 Envelope Encryption & Key Rotation (`core/crypto.py`)
All secrets at rest (`user_sessions.encrypted_tokens`, `user_mcp_credentials.encrypted_token`, `oidc_auth_states.encrypted_pkce_verifier`) use **AES-256-GCM**:
- Config provides a versioned keyring: `encryption.keys: {kid: <base64 32-byte key>}` and `encryption.active_key_id`.
- Wire format stored in `BYTEA`: `12-byte CSPRNG nonce || ciphertext || 16-byte GCM tag`, paired with `key_id TEXT` column.
- **Mandatory AAD Binding** (prevents cross-row ciphertext swapping in DB):
  - Sessions: `f"session:{session_id}:{user_subject}".encode()`
  - MCP credentials: `f"mcp_cred:{user_subject}:{mcp_server_id}".encode()`
  - OIDC state: `f"oidc_state:{state_hash}".encode()`
- Rotation: add new `kid` to `encryption.keys`, switch `active_key_id`, run `workbench rekey --target-key-id <new_kid>`, then retire old key.

### 4.4 Multi-Replica Okta Token Refresh Concurrency
Okta rotating refresh tokens trigger reuse detection and session revocation if two parallel browser requests refresh the same session concurrently across K8s replicas.
- **Proactive Refresh Window**: Trigger refresh when `access_token_expires_at <= now() + 90s`.
- **Non-Blocking DB Lease (Never hold a DB transaction across HTTP I/O)**:
  1. Execute atomic lease:
     ```sql
     UPDATE user_sessions
     SET refresh_locked_until = now() + interval '15 seconds'
     WHERE id = $1
       AND revoked_at IS NULL
       AND (refresh_locked_until IS NULL OR refresh_locked_until < now())
     RETURNING id, encrypted_tokens, key_id, user_subject;
     ```
  2. **Winner** calls Okta `/token` outside any DB transaction, decrypts/re-encrypts new tokens, updates `groups_snapshot`, `access_token_expires_at`, clears `refresh_locked_until = NULL`. If Okta returns `invalid_grant`, sets `revoked_at = now()` and returns `401`.
  3. **Loser replicas** poll DB every `200ms` (up to `5s`) until `access_token_expires_at > now() + 30s` or `revoked_at IS NOT NULL`, then proceed with the refreshed token (or return `401`/`503`).

### 4.5 `auth.mode: none` Production Guardrails
`validate_production_readiness()` runs at startup of `serve-api` and `run-worker` and **fails fast (exit non-zero)** when `app.environment == "production"` if any of the following hold:
- `auth.mode == "none"`
- `auth.cookie_secure == false`
- `encryption.keys` is empty, uses a known dev default, or `active_key_id` is missing
- `sandbox.backend == "docker"` (unless explicit `sandbox.allow_docker_in_prod: true`)
- `mcp.require_https == false` or `mcp.allowed_domains` is empty

### 4.6 Multi-Tenant RBAC & Permission Matrix
Ownership always keys on immutable **Okta `sub`** (never mutable email).

- **Effective Room Role Resolution**:
  $$\text{role} = \max\Big(\text{room.owner\_subject} \to \text{owner},\; \text{room\_members.role},\; \max_{g \in \text{session.groups}}(\text{room\_group\_grants}[g]),\; \text{visibility}=\text{'org\_wide'} \to \text{viewer}\Big)$$
  where $\text{viewer} < \text{editor} < \text{owner}$.
- **Privilege Escalation Defenses**:
  1. `room_group_grants.role` is restricted to `('editor', 'viewer')` in API and DB `CHECK` — group grants can **never** confer `owner`.
  2. The last explicit `owner` of a room cannot demote or remove themselves; org admins (`is_admin = true` via `auth.admin_groups`) have a break-glass `POST /v1/admin/rooms/{room_id}/transfer-owner` endpoint (audited in `audit_logs`) for offboarded owners.
  3. **No Okta JWT Exfiltration via Custom MCPs**: `mcp_servers.auth_mode = 'okta_passthrough'` is restricted **strictly to `is_org_catalog = true`** (enforced in API + DB `CHECK`). Custom MCPs may only use `user_secret` or `none` (when policy allows).
  4. **No URL-Swap Credential Harvesting**: For non-admin MCP servers, changing `url` or `auth_mode` atomically executes `DELETE FROM user_mcp_credentials WHERE mcp_server_id = $1` (or `url` is immutable after creation).
  5. **Anti-Enumeration & IDOR**: All child endpoints (`/v1/artifacts/{id}`, `/v1/chats/{id}`, `/v1/chats/{id}/approvals/{aid}`) resolve parent `room_id` from Postgres and verify effective room role. Callers lacking `viewer` access receive **`404 NOT_FOUND`** (never `403`).
  6. **Runtime Re-Check**: On every chat turn, `AgentOrchestrator` re-verifies that the caller has read access to every enabled `room_skills` and `room_mcp_servers` entry.
  7. **Strict Per-User Isolation**: Only the authenticated caller can send turns in a chat, approve/deny their own `tool_approvals` (`user_subject == caller.subject`), decrypt their own `user_mcp_credentials`, or execute in their own `sandbox_sessions` (`user_subject == caller.subject`).

| Action / Resource | `viewer` | `editor` | `owner` | `admin` |
| --- | :---: | :---: | :---: | :---: |
| View room, pinned docs, chats, artifacts, downloads, room PDF search | Yes | Yes | Yes | Own/Org-wide* |
| Create chat & run agent turns (using caller's own tokens, `user_secret`, sandbox) | No | Yes | Yes | — |
| Rename / delete a chat | No | Own chats | Any chat | — |
| Upload, version, revert, or soft-delete room artifacts | No | Yes | Yes | — |
| Pin / unpin Tracehound documents | No | Yes | Yes | — |
| Enable / disable accessible skills & org-catalog MCPs in room | No | Yes | Yes | — |
| Attach custom MCPs, edit `system_instructions`, manage members/groups/visibility, archive/delete room | No | No | Yes | — |
| Manage Org-Curated MCP Catalog, transfer orphaned room ownership, view `audit_logs` | No | No | No | Yes |

*\*Admins do not implicitly gain access to private user rooms; admin actions are scoped to org catalog, audit logs, sandbox ops, and audited break-glass ownership transfer.*

---

## 5. Storage, Nutanix Objects S3 & v1 Media Pipeline

### 5.1 Nutanix Objects S3 & MinIO Parity
- **S3 Client (`storage/blob_store.py`)**: `boto3`/`aioboto3` with `signature_version="s3v4"`, **`s3={"addressing_style": "path"}`**, and corporate CA verification (`verify="/etc/workbench/certs/ca.crt"`).
- **Bucket CORS**: `AllowedOrigins: [app.public_origin]`, `AllowedMethods: ["PUT", "GET", "HEAD"]`, `AllowedHeaders: ["Content-Type", "Content-MD5", "x-amz-*"]`, `ExposeHeaders: ["ETag"]`.
- **S3 Key Layout**:
  - Staging (24h S3 lifecycle expiry): `pending/{upload_id}`
  - Immutable versioned objects: `rooms/{room_id}/artifacts/{artifact_id}/v{ver}/raw`, `.../extracted.gz`, `.../thumb.webp`
  - Optional skill attachment files: `skills/{skill_id}/v{ver}/{filename}`

### 5.2 Race-Safe Two-Step Presigned Upload Protocol
Text/code/Markdown/HTML artifacts `<= 2 MB` may use the inline JSON endpoint (`POST /v1/rooms/{room_id}/artifacts`), which writes directly to S3 from `workbench-api`. All larger files, PDFs (`<= 100 MB`), and images (`<= 25 MB`) use the two-step presigned protocol:

1. **`POST /v1/rooms/{room_id}/artifacts/uploads/init`** (`editor+`, CSRF):
   - Validates `kind`, `mime_type`, `name`, and `declared_size_bytes <= max_size_for_kind`.
   - Atomically reserves room quota:
     ```sql
     UPDATE rooms
     SET storage_reserved_bytes = storage_reserved_bytes + $size
     WHERE id = $room_id
       AND deleted_at IS NULL
       AND storage_used_bytes + storage_reserved_bytes + $size <= storage_quota_bytes
     RETURNING id;
     ```
     Returns `413 QUOTA_EXCEEDED` if no row updated.
   - Inserts pending `room_artifact_versions` row (`upload_status = 'pending'`, `pending_key = 'pending/{upload_id}'`, `expected_size_bytes`, `expected_mime_type`, `upload_expires_at = now() + 15m`).
   - Returns `{upload_id, artifact_id, version, put_url, required_headers, expires_at}` where `put_url` is a **5–10 min** SigV4 presigned `PUT` signing exact `ContentLength` and `ContentType` (and optional `ContentMD5`).
2. **Browser executes direct `PUT` to Nutanix S3 / MinIO** with `required_headers`.
3. **`POST /v1/rooms/{room_id}/artifacts/uploads/{upload_id}/complete`** (`editor+`, CSRF):
   - Locks version row (`SELECT ... FOR UPDATE`), verifies `upload_status == 'pending'`, `created_by == caller.subject`, and `now() < upload_expires_at`. (If already `uploaded`, returns idempotent `200`.)
   - Outside the DB lock (or after releasing lock with `'completing'` state so DB tx never spans S3 I/O):
     - Runs `HeadObject(pending/{upload_id})` verifying `ContentLength == expected_size_bytes`.
     - Reads `Range: bytes=0-4095` and validates magic bytes:
       - PDF: starts with `%PDF-` at offset 0.
       - Images: valid PNG (`\x89PNG\r\n\x1a\n`), JPEG (`\xff\xd8\xff`), GIF (`GIF87a`/`GIF89a`), or WebP (`RIFF....WEBP`). Reject `image/svg+xml` from raster `image` kind.
       - Text/HTML/SVG: valid UTF-8 (no NUL bytes).
     - Server-side `CopyObject` from `pending/{upload_id}` to immutable `rooms/{room_id}/artifacts/{artifact_id}/v{ver}/raw` with `MetadataDirective='REPLACE'`, `ContentDisposition='attachment'`, `ContentType='application/octet-stream'` (raw HTML/SVG is never stored with inline executable content-type).
   - Commits atomic DB transaction: transitions `upload_status = 'uploaded'`, updates `room_artifacts.current_version`, moves `expected_size_bytes` from `storage_reserved_bytes` to `storage_used_bytes`, and enqueues `artifact_processing_jobs`.
   - Best-effort deletes `pending/{upload_id}` (backed by 24h S3 lifecycle + worker expired-pending reaper releasing `storage_reserved_bytes` when `upload_expires_at < now()`).

### 5.3 Artifact Types, Preview XSS Defenses & Worker Safety

| Artifact Kind | Size Cap | Worker Processing (`workbench-worker`) | Browser Preview & XSS Defense |
| --- | --- | --- | --- |
| `text` / `markdown` / `code` / `json` / `csv` / `log` | Inline `<= 2 MB`; Presigned `<= 10 MB` | Normalize UTF-8 → update `search_tsv` (Postgres FTS) + chunk/embed into `workbench_room_artifacts` if `> 4 KB` | Rendered safely via `react-markdown` (no raw HTML), JSON tree, CSV table, monospace log viewer |
| `html` / `svg` | Inline `<= 2 MB`; Presigned `<= 10 MB` | Strip tags → update `search_tsv` (keep raw markup in S3). **`image/svg+xml` MUST be classified here, never as `image`.** | **Never served inline from S3 or as `text/html`/`image/svg+xml` on Workbench origin.** Preview fetched via `GET /v1/artifacts/{id}/preview` (`application/json`, `nosniff`) and rendered in `<iframe srcDoc={...} referrerPolicy="no-referrer" />`: default `sandbox=""`, opt-in Interactive `sandbox="allow-scripts"` (**forbid** `allow-same-origin`, `allow-top-navigation`, `allow-popups`, `allow-forms`), with injected `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none';">`. |
| `pdf` | Presigned `<= 100 MB` | Pure-Python `pypdf` in spawned subprocess (`RLIMIT_AS=512MB`, wall timeout `60s`, max `500` pages, max `10 MB` extracted text with `extraction_truncated=true`). Writes `extracted.gz` to S3, updates `search_tsv`, chunks & embeds per page into Qdrant (`page_number` metadata). | Short-lived presigned `GET` from distinct S3 origin (`ResponseContentDisposition='inline'`, `ResponseContentType='application/pdf'`). Rendered via `pdf.js` with **`isEvalSupported: false, enableScripting: false`**. |
| `image` (`png/jpeg/webp/gif`) | Presigned `<= 25 MB` | Pillow with `Image.MAX_IMAGE_PIXELS = 40_000_000`, max `12000x12000`, `img.verify()`, frame 0 for animated GIFs, `ImageOps.exif_transpose()`, strips all EXIF/ICC metadata, saves `thumb.webp` to S3. | Short-lived presigned `GET` for `thumb.webp` rail + full-res lightbox; attachable to vision-capable chat turns. |

- **Download Security (`GET /v1/artifacts/{id}/download`)**: Always forces `Content-Type: application/octet-stream`, `Content-Disposition: attachment; filename="<sanitized>"`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`.

### 5.4 Qdrant Room Vector Store (`workbench_room_artifacts`) & Soft-Delete GC
- **Qdrant Schema**: Matches Tracehound's `v1.12.5` setup:
  - Named `"dense"` vector: `size=768` (or configured MRL dim), `Cosine`, `on_disk=True`, `ScalarQuantization(type="int8", quantile=0.99, always_ram=True)`.
  - Named `"sparse"` vector: `Modifier.IDF` (local FastEmbed `Qdrant/bm25`).
  - Startup embedding `fingerprint()` guard stored in Workbench Postgres (`system_metadata` table) — fails fast on mismatch.
  - Payload indexes: `room_id` (`KEYWORD`, **`is_tenant=True`**), `artifact_id` (`KEYWORD`), `version` (`INTEGER`), `page_number` (`INTEGER`), `chunk_index` (`INTEGER`).
- **Tenant Isolation**: `RoomVectorStore.search(room_id: UUID, ...)` requires a non-optional `room_id` and unconditionally injects `FieldCondition(key="room_id", match=MatchValue(value=str(room_id)))`.
- **Hardened Versioned Swap**: Point IDs use `uuid5(WORKBENCH_NS, f"{artifact_id}:{version}:{chunk_index}")`. Worker upserts with `wait=True`, then deletes stale chunks: `DELETE WHERE room_id == R AND artifact_id == A AND version != V`.
- **Soft-Delete Leakage Prevention**: Soft-deleting an artifact or room immediately enqueues a high-priority `delete_vectors` job (do **not** wait 30 days), AND `RoomVectorStore.search()` post-filters results against active Postgres `room_artifacts` (`deleted_at IS NULL AND version == current_version`).
- **30-Day Soft-Delete GC Ordering** (under worker Postgres advisory lock):
  1. Delete S3 objects (`raw`, `extracted.gz`, `thumb.webp`) — idempotent.
  2. Delete Qdrant vectors by `artifact_id`/`room_id` — idempotent backstop.
  3. Hard-delete Postgres rows and decrement `rooms.storage_used_bytes` only after S3 deletion succeeds.

---

## 6. Agent Loop, Skills (`SKILL.md`), Internal MCPs & HITL Approvals

### 6.1 Control-Plane Agent Orchestrator (`agent/orchestrator.py`)
- **Multi-Turn LLM Adapter (`agent/llm_client.py`)**: Independent from Tracehound's single-turn `LLMProvider`. Supports `openai_compatible` (vLLM chat completions with tool calling + image URL/base64 vision parts) and `gemini_ai_studio`, reusing Tracehound's `httpx.AsyncClient` TLS/mTLS (`ca_bundle_path`, `client_cert_path`, `client_key_path`), `tenacity` backoff, and `asyncio.Semaphore` concurrency patterns.
- **Turn Concurrency & Guardrails**:
  - `room_chats.active_turn_id` enforces a single active turn per chat (`409 TURN_IN_PROGRESS` if concurrent).
  - Hard loop limits: `max_tool_iterations = 15`, `max_turn_seconds = 300`, tool output truncated at `32 KB` (with truncation notice; full outputs saved as artifacts when needed).
  - Cooperative cancellation via `POST /v1/chats/{chat_id}/cancel` (sets cancellation flag in Postgres; checked between iterations & forwarded to active sandbox `exec` kill).
- **Built-in Control-Plane Tools** (auto-approved; strictly room-scoped):
  - `search_room_artifacts(query, artifact_ids?, limit=8)` — Hybrid Qdrant + Postgres FTS search scoped to current `room_id`, returning page-numbered citations.
  - `load_skill(slug)` — Progressive disclosure loader for enabled room skills.
  - `save_artifact(name, kind, content, change_summary?)` — Creates/versions text/Markdown/code/HTML/SVG room artifacts (`v1 → v2`) and emits `artifact_created`/`artifact_updated`.
  - Sandbox tools (`exec_shell`, `read_file`, `write_file`, `edit_file`, `list_files`) — Executed in the caller's zero-credential ephemeral sandbox (see §7).

### 6.2 Multi-Replica-Safe HITL Tool Approval Flow
In-memory `asyncio.Event` pauses break across K8s replicas and ingress idle timeouts. Workbench uses a **DB-backed pause-and-resume** protocol:

1. **Tool Approval Policy**:
   - Built-in control-plane & sandbox tools: **auto-execute**.
   - **Org-Catalog MCPs (`is_org_catalog = true`)**: Auto-execute if `tool_name` is in `mcp_servers.tool_policy.auto_approve_tools` (pre-seeded for Tracehound), OR if `tool_policy.trust_readonly_hint == true` and tool metadata has `readOnlyHint: true`. Otherwise require HITL approval.
   - **Custom MCPs (`is_org_catalog = false`)**: **Never** trust `readOnlyHint`; **always** require HITL approval.
2. **Pause Phase**:
   - Compute `arguments_sha256 = SHA-256(canonical_json(arguments))`.
   - Persist assistant `chat_messages` row (`status = 'awaiting_approval'`) and insert `tool_approvals` row (`status = 'pending'`, `expires_at = now() + 15m`, `user_subject = caller.subject`).
   - Emit SSE `approval_required` event containing `{approval_id, tool_call_id, mcp_server_id, server_name, tool_name, arguments, arguments_sha256, expires_at}`.
   - **Cleanly close the SSE stream** (zero held HTTP connections across replicas).
3. **Resume Phase (`POST /v1/chats/{chat_id}/approvals/{approval_id}`, CSRF-protected)**:
   - Body: `{"decision": "approve" | "deny", "arguments_sha256": "<sha256>"}`.
   - Any replica can handle the request: verifies `tool_approvals.user_subject == caller.subject`, room `editor+` access, and exact `arguments_sha256` match.
   - Atomically transitions state:
     ```sql
     UPDATE tool_approvals
     SET status = $decision_status, decided_at = now()
     WHERE id = $approval_id AND chat_id = $chat_id AND user_subject = $sub
       AND status = 'pending' AND expires_at > now() AND arguments_sha256 = $sha
     RETURNING *;
     ```
     Returns `409 APPROVAL_NOT_PENDING` if already decided or expired.
   - Returns an **SSE stream** executing the approved MCP call (or injecting a tool-denied result on `"deny"`) and continuing the agent turn loop to completion (or next approval).

### 6.3 Concrete SSE Wire Protocol
- **Headers**: `Content-Type: text/event-stream`, `Cache-Control: no-cache, no-store`, `X-Accel-Buffering: no`.
- **Heartbeats**: `: keepalive\n\n` every `15s` to traverse proxies cleanly.
- **Event Envelope**: Monotonic per-turn `id: <int>`, `event: <type>`, `data: <json>\n\n`:

| Event Type | Payload Schema |
| --- | --- |
| `turn_started` | `{"turn_id": "uuid", "message_id": "uuid", "chat_id": "uuid"}` |
| `text_delta` | `{"delta": "string"}` |
| `tool_call` | `{"tool_call_id": "str", "source": "builtin\|sandbox\|mcp", "server_name"?: "str", "tool_name": "str", "arguments": {...}}` |
| `tool_result` | `{"tool_call_id": "str", "status": "ok\|error\|denied", "summary": "str", "truncated": bool}` |
| `sandbox_output` | `{"tool_call_id": "str", "stream": "stdout\|stderr", "chunk": "str"}` |
| `approval_required` | `{"approval_id": "uuid", "tool_call_id": "str", "mcp_server_id": "uuid", "server_name": "str", "tool_name": "str", "arguments": {...}, "arguments_sha256": "str", "expires_at": "iso8601"}` |
| `citation` | `{"index": 1, "source": "tracehound\|room_artifact", "title": "str", "parent_doc_id"?: "str", "url"?: "str", "artifact_id"?: "uuid", "version"?: int, "page_number"?: int, "snippet": "str"}` |
| `artifact_created` / `artifact_updated` | `{"artifact_id": "uuid", "name": "str", "kind": "str", "version": int}` |
| `turn_completed` | `{"turn_id": "uuid", "message_id": "uuid", "status": "completed\|cancelled\|awaiting_approval", "usage": {"prompt_tokens": int, "completion_tokens": int}}` |
| `error` | `{"code": "str", "message": "str", "retryable": bool}` |

- **Client Reconnect**: Because messages, citations, produced artifacts, and pending `tool_approvals` are checkpointed in Postgres, a reconnecting SPA calls `GET /v1/chats/{chat_id}/messages` to recover complete state without losing approvals or outputs.

### 6.4 Skills (`SKILL.md`) Schema & Progressive Disclosure (`agent/skills.py`)
- Parsed strictly with `yaml.safe_load` (never `yaml.load`).
- Frontmatter schema (Pydantic validated):
  - `name` / `slug`: required, regex `^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$`.
  - `description`: required, single-line plain text, `<= 300` chars (newlines, control chars, and Markdown headings stripped to mitigate system-prompt injection).
  - `tags`: optional `list[str]` (max 10 tags, `<= 32` chars each).
  - `allowed_tools`: optional `list[str]` (advisory filter).
  - Body markdown: `<= 64 KB`.
- **Progressive Disclosure**: Chat system prompt receives only a compact catalog of enabled skills (`slug` + sanitized `description`). When the agent invokes `load_skill(slug)`, the tool verifies caller access and returns:
  ```xml
  <skill name="<slug>" trust="org|user">
  ...body_markdown...
  </skill>
  ```
- Version history stored in `skill_versions`; Okta group sharing stored in normalized `skill_group_grants`.

### 6.5 Internal MCP Client & SSRF-Pinned `httpx2` Transport (`agent/mcp_client.py`, `agent/ssrf.py`)
- **Allowed Transports**: `transport IN ('streamable_http', 'sse')`. `stdio` transport is **explicitly forbidden**.
- **SSRF & DNS-Rebinding Defense (`SSRFGuardedTransport` for `httpx2.AsyncClient`)**:
  Corporate internal MCPs (`*.corp.internal`) resolve to RFC1918 addresses, so blanket RFC1918 blocking is incorrect. Instead, the custom `httpx2` transport enforces all five controls atomically on every connection:
  1. **URL & Scheme Policy**: Require `https://` when `mcp.require_https == true` (prod default); require hostname to match admin-configured `mcp.allowed_domains` (exact or wildcard `*.corp.internal`); allow only `mcp.allowed_ports` (default `[443]`); reject IP literals and embedded `user:pass@host` credentials.
  2. **Single-Resolution IP Validation**: Resolve DNS once via `socket.getaddrinfo`, normalize IPv4-mapped IPv6 addresses (`ip.ipv4_mapped or ip`), and reject:
     - Loopback (`127.0.0.0/8`, `::1/128`), link-local / cloud metadata (`169.254.0.0/16`, `fe80::/10`), unspecified (`0.0.0.0/8`, `::`), multicast, reserved;
     - Admin-configured `mcp.blocked_cidrs` (K8s Pod/Service/CoreDNS CIDRs, Postgres/Qdrant/Nutanix/vLLM control subnets).
  3. **Socket IP Pinning**: Connect TCP directly to the validated IP address while preserving the original `Host` header and TLS SNI (`server_hostname`) verified against the corporate CA bundle — completely eliminating DNS-rebinding TOCTOU windows.
  4. **No Redirects & Resource Caps**: `follow_redirects=False`, per-call timeout `30s`, max response body `2 MB`.
  5. **Defense in Depth**: Matched by K8s `NetworkPolicy` egress rules on `workbench-api`.
- **Shared-Room `user_secret` Behavior**: Credentials are stored per `(user_subject, mcp_server_id)`. If a room has a `user_secret` MCP enabled and the current caller has not saved their own PAT, `MCPClientManager` omits that server's tools for the turn and emits a non-fatal warning in `turn_started` metadata so the UI shows a "Configure your credentials for `<server>`" banner — **never** falling back to another user's secret.

---

## 7. Code Execution Sandbox Architecture

### 7.1 Zero-Credential Boundary & Lifecycle Sequence

```mermaid
sequenceDiagram
    participant U as User Browser
    participant CP as workbench-api (Control Plane)
    participant S3 as Nutanix Objects S3
    participant SB as Sandbox Pod (:8088, Zero Egress, Zero Secrets)

    U->>CP: POST /v1/chats/{id}/turns (SSE)
    CP->>CP: Agent Loop (vLLM/Gemini + Tracehound MCP + Room PDF Search)
    CP->>SB: mTLS POST /v1/claim (injects 256-bit session_token into runner RAM)
    CP->>S3: Read authorized room artifacts
    CP->>SB: PUT /v1/files/inputs/{path} (streamed, path-validated)
    CP->>SB: POST /v1/exec (python/bash, timeout + 1MB cap)
    SB-->>CP: Stream NDJSON stdout/stderr
    CP-->>U: SSE sandbox_output delta
    CP->>SB: GET /v1/files/outputs + GET /v1/files/outputs/{path} (O_NOFOLLOW, caps)
    CP->>S3: Promote outputs as Room Artifacts (content-sniffed MIME, HTML sandboxed)
    CP-->>U: SSE artifact_created -> opens Right-Pane Preview
```

### 7.2 Warm-Pool Auth Paradox & Runner HTTP Protocol (`:8088`)
Pre-warmed pods share a single `SandboxTemplate`, so static env secrets would be shared across pods and readable by untrusted code running as UID `10001` via `/proc/<pid>/environ`.

- **Zero-Secret mTLS + One-Shot Claim Protocol**:
  1. `SandboxTemplate` mounts **only the public client CA certificate** (verifying `workbench-api`'s mTLS client cert) and a per-pod self-signed or cert-manager server cert. Zero secrets exist in pod env or filesystem.
  2. On claim, `workbench-api` connects over mTLS to `https://<pod-ip>:8088` and invokes one-shot `POST /v1/claim` with a fresh 256-bit `session_token`. `sandbox-runner` stores `session_token` **in memory only** and rejects any subsequent `/v1/claim` with `409 Conflict`.
  3. All subsequent calls require both valid mTLS client cert AND `Authorization: Bearer <session_token>`.
  4. `sandbox-runner` executes `exec` commands with a scrubbed environment (`env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/workspace TMPDIR=/tmp`), in a dedicated process group (`start_new_session=True`), killing the entire process group (`os.killpg`) on timeout or cancel.

| Runner Endpoint | Method | Contract |
| --- | --- | --- |
| `/healthz` | `GET` | Unauthenticated K8s readiness/liveness probe (`200 {"status":"ok","claimed":bool}`). |
| `/v1/claim` | `POST` | mTLS-only one-shot claim: `{"session_token": str, "session_id": str}` → `200` or `409`. |
| `/v1/exec` | `POST` | `{"command": str, "cwd": "/workspace", "timeout_seconds": 60, "max_output_bytes": 1048576}` → NDJSON stream of `{"stream": "stdout"\|"stderr", "chunk": str}` ending with `{"exit_code": int, "timed_out": bool, "truncated": bool}`. |
| `/v1/files/inputs/{rel_path:path}` | `PUT` | Streams input file into `/workspace/inputs/{rel_path}` (`O_NOFOLLOW`, creates subdirs, max `100 MB`). |
| `/v1/files/outputs` | `GET` | Lists regular files under `/workspace/outputs/` with `{path, size_bytes, sha256}` (skips/flags non-regular files). |
| `/v1/files/outputs/{rel_path:path}` | `GET` | Streams single output file (`O_NOFOLLOW`, `S_ISREG` verified). |
| `/v1/files/{read,write,edit,list}` | `POST` | Workspace file tools for the agent loop, strictly confined to `/workspace`. |

### 7.3 `/workspace/inputs/` & `/workspace/outputs/` Safety Defenses
- **Path & File-Type Validation (enforced in both `sandbox-runner` and `workbench-api`)**:
  - Normalize paths; reject absolute paths, `..`, NUL bytes, and path segments `> 255` bytes.
  - Open files with `os.O_NOFOLLOW` + verify `stat.S_ISREG(os.lstat(path).st_mode)` — strictly rejecting symlinks, FIFOs/named pipes, Unix sockets, and device nodes.
  - Verify `os.path.realpath(path)` stays strictly inside `/workspace/inputs` or `/workspace/outputs`.
- **Output Promotion Caps & Re-Classification**:
  - Per-turn promotion limits: max `20` files, `50 MB` per file, `100 MB` total.
  - Verify room storage quota before writing to S3.
  - Strictly re-classify MIME/kind via magic-byte/UTF-8 sniffing + allowlist (generated `.html`/`.svg` are always classified as sandboxed `html`/`svg` artifacts).

### 7.4 Pluggable `SandboxManager` Backends & K8s Hardening
1. **`k8s_agent_sandbox` (Production Primary)**: Uses Kubernetes SIG Apps `agent-sandbox` CRDs (`SandboxTemplate` + `SandboxWarmPool` + `SandboxClaim`) targeting `10–30` pre-warmed pods (`< 500ms` claim) on tainted nodes (`workload=sandbox:NoSchedule`) with `RuntimeClass` **`gvisor` (`runsc`)** or **`kata`**.
2. **`k8s_pod` (CRD-Free Fallback)**: Manages a warm pool of labeled plain Pods in `workbench-sandboxes` directly via the Kubernetes API when cluster admins cannot install CRDs.
3. **`docker` (Single-VM Dev / Small Teams)**: Spins ephemeral containers with `--cap-drop ALL`, `--pids-limit 128`, `--memory 1g`, `--cpus 1`, `--read-only`, `--tmpfs /tmp:size=256m`, `--tmpfs /workspace:size=1g`, attached to a dedicated **Docker `--internal` bridge network** (blocks all internet/LAN egress while allowing `workbench-api ↔ sandbox-runner:8088` RPC; `--network none` is NOT used because it would block Runner HTTP RPC), managed through a restricted `docker-socket-proxy` (containers/networks API only).

- **K8s Pod Security (`restricted`), NetworkPolicy, RBAC & Reaper**:
  - Namespace `workbench-sandboxes` labeled `pod-security.kubernetes.io/enforce: restricted`.
  - Pod spec: `runAsNonRoot: true`, `runAsUser: 10001`, `runAsGroup: 10001`, `readOnlyRootFilesystem: true` (writable `emptyDir` with `sizeLimit` on `/workspace` `2Gi` and `/tmp` `512Mi`), `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `seccompProfile.type: RuntimeDefault`, `automountServiceAccountToken: false`, **`enableServiceLinks: false`** (prevents K8s service env injection), `hostNetwork/PID/IPC: false`, limits `cpu: "2"`, `memory: "2Gi"`, `ephemeral-storage: "2Gi"`, PIDs `128`.
  - `NetworkPolicy` in `workbench-sandboxes`: `egress: []` (blocks all corporate intranet, metadata `169.254.169.254`, K8s API, DBs, internet, and DNS tunneling; optional explicit egress rule only if admin enables internal PyPI/npm mirror); `ingress` strictly from `workbench-api` pods in namespace `workbench` on TCP `:8088` (blocks sandbox-to-sandbox traffic).
  - `workbench-api` ServiceAccount receives a namespace-scoped **`Role`** in `workbench-sandboxes` (never a `ClusterRole`).
  - **Lifecycle, Caps & Reaper**: One sandbox bound to `(room_id, chat_id, user_subject)`. Idle timeout `20m`, hard max lifetime `2h`, max `2` active sandboxes per user, max `200` globally. **Always destroyed on release — never returned to the warm pool.** A 60-second `workbench-worker` reaper (under advisory lock) terminates expired sessions and reconciles orphan pods/containers.

---

## 8. Concrete REST + SSE API Specification

### 8.1 Conventions
- **Error Envelope**: All `4xx`/`5xx` responses return:
  ```json
  {"error": {"code": "STRING_CODE", "message": "Human-readable detail", "request_id": "uuid", "details": {}}}
  ```
- **Pagination**: Cursor-based (`?cursor=<opaque>&limit=50`, max `100`) returning `{"items": [...], "next_cursor": str | null}`.
- **CSRF Column**: `Yes` means `Origin` check + `X-CSRF-Token` header required (see §4.2).

### 8.2 Endpoints by Router

#### Auth Router (`api/auth.py`)
| Method & Path | Auth / Role | CSRF | Request / Response |
| --- | --- | :---: | --- |
| `GET /v1/auth/login` | Public | No | `?return_to=/...` → `302` redirect to Okta `/authorize` |
| `GET /v1/auth/callback` | Public | No | `?code=...&state=...` → sets session/CSRF cookies, `302` to `return_to` |
| `GET /v1/auth/me` | Authenticated | No | `200 {"subject", "email", "display_name", "is_admin", "groups", "csrf_token", "auth_mode", "features": {"sandbox_enabled", "tracehound_llm_enabled"}}` |
| `POST /v1/auth/logout` | Authenticated | Yes | `204` (revokes session, terminates session sandboxes, clears cookies) |
| `POST /v1/auth/logout-all` | Authenticated | Yes | `204` (revokes all caller sessions & sandboxes) |

#### Tracehound Search Proxy Router (`api/search_proxy.py`)
| Method & Path | Auth / Role | CSRF | Request / Response |
| --- | --- | :---: | --- |
| `POST /v1/search` | Authenticated | Yes | Proxies Tracehound `POST /v1/search` (`SearchRequest` → `SearchResponse`) |
| `GET /v1/documents/{parent_doc_id:path}` | Authenticated | No | `?chunk_index=&window=2` → proxies Tracehound `GET /v1/documents/{parent_doc_id:path}` |
| `GET /v1/sources` | Authenticated | No | Proxies Tracehound `GET /v1/sources` |
| `POST /v1/feedback` | Authenticated | Yes | Proxies Tracehound `POST /v1/feedback` (`202`) |
| `POST /v1/answer` | Authenticated | Yes | Proxies Tracehound `POST /v1/answer` (JSON or SSE) |

#### Rooms, ACLs & Pins Router (`api/rooms.py`)
| Method & Path | Auth / Role | CSRF | Request / Response |
| --- | --- | :---: | --- |
| `GET /v1/rooms` | Authenticated | No | `?scope=mine\|shared\|org_wide&q=&archived=false` → paginated `RoomSummary[]` (includes caller's `effective_role`) |
| `POST /v1/rooms` | Authenticated | Yes | `{name, description?, system_instructions?, visibility="private", default_search_scope?}` → `201 RoomDetail` |
| `GET /v1/rooms/{room_id}` | `viewer+` | No | `200 RoomDetail` (includes quotas, member counts, enabled skills/MCPs) |
| `PATCH /v1/rooms/{room_id}` | `owner` | Yes | `{name?, description?, system_instructions?, visibility?, default_search_scope?, archived?}` → `200 RoomDetail` |
| `DELETE /v1/rooms/{room_id}` | `owner` | Yes | `204` (soft-deletes room + enqueues immediate `delete_vectors` job) |
| `GET /v1/rooms/{room_id}/members` | `viewer+` | No | `200 {"members": [...], "group_grants": [...]}` |
| `POST /v1/rooms/{room_id}/members` | `owner` | Yes | `{email_or_subject, role: "owner"\|"editor"\|"viewer"}` → `201` |
| `PATCH /v1/rooms/{room_id}/members/{subject}` | `owner` | Yes | `{role}` → `200` (rejects removing/demoting last `owner`) |
| `DELETE /v1/rooms/{room_id}/members/{subject}` | `owner` | Yes | `204` (rejects removing last `owner`) |
| `POST /v1/rooms/{room_id}/groups` | `owner` | Yes | `{okta_group, role: "editor"\|"viewer"}` → `201` |
| `DELETE /v1/rooms/{room_id}/groups/{okta_group}` | `owner` | Yes | `204` |
| `GET /v1/rooms/{room_id}/pins` | `viewer+` | No | `200 {"items": PinnedDoc[]}` |
| `POST /v1/rooms/{room_id}/pins` | `editor+` | Yes | `{parent_doc_id, title, source_type, url, note?}` → `201 PinnedDoc` |
| `DELETE /v1/rooms/{room_id}/pins/{pin_id}` | `editor+` | Yes | `204` |
| `POST /v1/rooms/{room_id}/search` | `viewer+` | Yes | `{query, artifact_ids?, limit=10}` → room-scoped hybrid Qdrant + Postgres FTS artifact hits with `page_number` & snippets |

#### Chats, Agent Turns & HITL Approvals Router (`api/chats.py`)
| Method & Path | Auth / Role | CSRF | Request / Response |
| --- | --- | :---: | --- |
| `GET /v1/rooms/{room_id}/chats` | `viewer+` | No | Paginated `ChatSummary[]` |
| `POST /v1/rooms/{room_id}/chats` | `editor+` | Yes | `{title?}` → `201 ChatDetail` |
| `PATCH /v1/chats/{chat_id}` | Creator or `owner` | Yes | `{title}` → `200 ChatDetail` |
| `DELETE /v1/chats/{chat_id}` | Creator or `owner` | Yes | `204` (terminates active sandbox if any) |
| `GET /v1/chats/{chat_id}/messages` | `viewer+` | No | Paginated `ChatMessage[]` + `pending_approvals[]` (filtered to `caller.subject`) |
| `POST /v1/chats/{chat_id}/turns` | `editor+` | Yes | `{content, attached_artifact_ids?, model_override?, enable_sandbox=true}` → **SSE stream** (§6.3) |
| `POST /v1/chats/{chat_id}/approvals/{approval_id}` | `editor+` & owner of approval | Yes | `{decision: "approve"\|"deny", arguments_sha256}` → **SSE stream** resuming turn (§6.2) |
| `POST /v1/chats/{chat_id}/cancel` | `editor+` & active turn caller | Yes | `202 {"cancelled": true}` |

#### Artifacts & Presigned Uploads Router (`api/artifacts.py`)
| Method & Path | Auth / Role | CSRF | Request / Response |
| --- | --- | :---: | --- |
| `GET /v1/rooms/{room_id}/artifacts` | `viewer+` | No | `?kind=&q=&cursor=&limit=` → paginated `ArtifactSummary[]` |
| `POST /v1/rooms/{room_id}/artifacts` | `editor+` | Yes | Inline text/code/MD/HTML/SVG upload (`<= 2 MB`): `{name, kind, mime_type, content, change_summary?, artifact_id?}` → `201 ArtifactDetail` |
| `POST /v1/rooms/{room_id}/artifacts/uploads/init` | `editor+` | Yes | `{name, kind, mime_type, declared_size_bytes, content_sha256?, artifact_id?, change_summary?}` → `201 {upload_id, artifact_id, version, put_url, required_headers, expires_at}` |
| `POST /v1/rooms/{room_id}/artifacts/uploads/{upload_id}/complete` | `editor+` & uploader | Yes | `{etag?}` → `200 ArtifactDetail` (verifies `HeadObject` + magic bytes + `CopyObject` + enqueues job) |
| `GET /v1/artifacts/{artifact_id}` | `viewer+` | No | `200 ArtifactDetail` (current version metadata, processing status, `extraction_truncated`) |
| `GET /v1/artifacts/{artifact_id}/versions` | `viewer+` | No | `200 {"versions": ArtifactVersion[]}` |
| `POST /v1/artifacts/{artifact_id}/revert` | `editor+` | Yes | `{target_version: int, change_summary?}` → `200 ArtifactDetail` (creates new version pointing to target S3 object) |
| `GET /v1/artifacts/{artifact_id}/preview` | `viewer+` | No | `?version=` → **`application/json`** `{"artifact_id", "version", "kind", "mime_type", "content_text", "truncated"}` for text/code/MD/HTML/SVG (`nosniff`; never raw HTML/SVG) |
| `GET /v1/artifacts/{artifact_id}/presign-view` | `viewer+` | No | `?version=&variant=raw\|thumb` → `200 {"url", "expires_at"}` (allowed **only** for `pdf` and raster `image`; never `html`/`svg`) |
| `GET /v1/artifacts/{artifact_id}/download` | `viewer+` | No | `?version=` → streams bytes with `Content-Type: application/octet-stream`, `Content-Disposition: attachment`, `CSP: default-src 'none'; sandbox` |
| `DELETE /v1/artifacts/{artifact_id}` | `editor+` | Yes | `204` (soft-deletes artifact + immediately enqueues `delete_vectors` job) |

#### Skills & MCP Servers Routers (`api/skills.py`, `api/mcp_servers.py`)
| Method & Path | Auth / Role | CSRF | Request / Response |
| --- | --- | :---: | --- |
| `GET /v1/skills` | Authenticated | No | `?scope=mine\|shared\|org_wide&q=` → accessible `SkillSummary[]` |
| `POST /v1/skills` | Authenticated | Yes | `{skill_markdown, visibility="private", group_grants?: [str]}` → `201 SkillDetail` (parses/validates `SKILL.md`) |
| `GET /v1/skills/{skill_id}` | Readable | No | `200 SkillDetail` + version history |
| `PUT /v1/skills/{skill_id}` | Owner | Yes | `{skill_markdown, visibility?, group_grants?, change_summary?}` → `200 SkillDetail` (creates new `skill_versions` row) |
| `DELETE /v1/skills/{skill_id}` | Owner | Yes | `204` |
| `PUT /v1/rooms/{room_id}/skills` | `editor+` | Yes | `{skill_ids: [UUID]}` → `200` (validates caller can read each skill) |
| `GET /v1/mcp-servers` | Authenticated | No | Accessible org-catalog + caller/shared custom MCPs (includes `has_user_credential: bool`, never secret value) |
| `POST /v1/mcp-servers` | Authenticated | Yes | `{name, url, transport, auth_mode: "user_secret"\|"none", visibility}` → `201` (validates SSRF URL rules; rejects `okta_passthrough`) |
| `PATCH /v1/mcp-servers/{server_id}` | Owner / Admin | Yes | Updates metadata; URL/auth_mode change atomically purges `user_mcp_credentials` |
| `DELETE /v1/mcp-servers/{server_id}` | Owner / Admin | Yes | `204` |
| `PUT /v1/mcp-servers/{server_id}/credentials` | Authenticated (readable server) | Yes | `{secret_value}` → `204` (AES-256-GCM encrypted per caller) |
| `DELETE /v1/mcp-servers/{server_id}/credentials` | Authenticated | Yes | `204` |
| `POST /v1/mcp-servers/{server_id}/test` | Authenticated (readable server) | Yes | Performs SSRF-guarded `list_tools()` probe with caller's auth → `200 {"ok": bool, "tools": [...], "error"?: str}` |
| `PUT /v1/rooms/{room_id}/mcp-servers` | `editor+` (org catalog) / `owner` (custom MCPs) | Yes | `{mcp_server_ids: [UUID]}` → `200` |

#### Admin, Health & Metrics Router (`api/admin.py`)
| Method & Path | Auth / Role | CSRF | Request / Response |
| --- | --- | :---: | --- |
| `POST /v1/admin/mcp-catalog` | `admin` | Yes | Creates/updates org-catalog MCP (`is_org_catalog=true`, allows `okta_passthrough` and `tool_policy`) |
| `POST /v1/admin/rooms/{room_id}/transfer-owner` | `admin` | Yes | `{new_owner_subject, reason}` → `200` (audited break-glass transfer) |
| `GET /v1/admin/audit-logs` | `admin` | No | Paginated `AuditLog[]` |
| `GET /v1/admin/sandboxes` | `admin` | No | Active sandbox sessions + pool stats |
| `GET /health/live` | Public | No | `200 {"status": "ok"}` |
| `GET /health/ready` | Public | No | Checks Postgres, Qdrant, S3 bucket, optional Tracehound/LLM connectivity → `200` or `503` |
| `GET /metrics` | Internal / Scraped | No | Prometheus metrics |

---

## 9. Concrete PostgreSQL Schema (DDL, Job Queue & PgBouncer)

Workbench follows Tracehound's migration convention: idempotent `SCHEMA_SQL` applied by `workbench migrate` (no Alembic).

### 9.1 Core DDL (`storage/schema.py`)

```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 0. System metadata (embedding fingerprint guard, schema version)
CREATE TABLE IF NOT EXISTS system_metadata (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 1. Identity & BFF Sessions
CREATE TABLE IF NOT EXISTS user_profiles (
    subject TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_user_profiles_email_lower ON user_profiles (lower(email));

CREATE TABLE IF NOT EXISTS oidc_auth_states (
    state_hash TEXT PRIMARY KEY,
    nonce TEXT NOT NULL,
    encrypted_pkce_verifier BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    return_to TEXT NOT NULL DEFAULT '/',
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_oidc_auth_states_expires ON oidc_auth_states (expires_at);

CREATE TABLE IF NOT EXISTS user_sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    token_hash TEXT NOT NULL UNIQUE,
    user_subject TEXT NOT NULL REFERENCES user_profiles(subject) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    groups_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_admin BOOLEAN NOT NULL DEFAULT FALSE,
    encrypted_tokens BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    access_token_expires_at TIMESTAMPTZ NOT NULL,
    refresh_locked_until TIMESTAMPTZ,
    idle_expires_at TIMESTAMPTZ NOT NULL,
    absolute_expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_subject ON user_sessions (user_subject) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_user_sessions_expiry ON user_sessions (absolute_expires_at);

-- 2. Rooms, RBAC & Pinned Tracehound Docs
CREATE TABLE IF NOT EXISTS rooms (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
    description TEXT NOT NULL DEFAULT '',
    system_instructions TEXT NOT NULL DEFAULT '',
    default_search_scope JSONB NOT NULL DEFAULT '{}'::jsonb,
    owner_subject TEXT NOT NULL REFERENCES user_profiles(subject),
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'org_wide')),
    storage_quota_bytes BIGINT NOT NULL DEFAULT 2147483648 CHECK (storage_quota_bytes > 0),
    storage_used_bytes BIGINT NOT NULL DEFAULT 0 CHECK (storage_used_bytes >= 0),
    storage_reserved_bytes BIGINT NOT NULL DEFAULT 0 CHECK (storage_reserved_bytes >= 0),
    archived_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_rooms_owner ON rooms (owner_subject) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_rooms_visibility ON rooms (visibility) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_rooms_deleted_at ON rooms (deleted_at) WHERE deleted_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS room_members (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_subject TEXT NOT NULL REFERENCES user_profiles(subject) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    added_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, user_subject)
);
CREATE INDEX IF NOT EXISTS idx_room_members_user ON room_members (user_subject);

CREATE TABLE IF NOT EXISTS room_group_grants (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    okta_group TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('editor', 'viewer')),
    added_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, okta_group)
);
CREATE INDEX IF NOT EXISTS idx_room_group_grants_group ON room_group_grants (okta_group);

CREATE TABLE IF NOT EXISTS room_pinned_docs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    parent_doc_id TEXT NOT NULL,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    url TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    pinned_by TEXT NOT NULL,
    pinned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (room_id, parent_doc_id)
);

-- 3. Multi-Turn Chats & Multi-Replica HITL Approvals
CREATE TABLE IF NOT EXISTS room_chats (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT 'New Chat',
    created_by TEXT NOT NULL,
    active_turn_id UUID,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_room_chats_room_updated ON room_chats (room_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    chat_id UUID NOT NULL REFERENCES room_chats(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK (seq > 0),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool', 'system')),
    content TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed'
        CHECK (status IN ('streaming', 'awaiting_approval', 'completed', 'cancelled', 'failed')),
    model TEXT,
    tool_calls JSONB NOT NULL DEFAULT '[]'::jsonb,
    citations JSONB NOT NULL DEFAULT '[]'::jsonb,
    attached_artifact_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    produced_artifact_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (chat_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_seq ON chat_messages (chat_id, seq);

CREATE TABLE IF NOT EXISTS tool_approvals (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    chat_id UUID NOT NULL REFERENCES room_chats(id) ON DELETE CASCADE,
    message_id UUID NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_subject TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    mcp_server_id UUID NOT NULL,
    tool_name TEXT NOT NULL,
    arguments_json JSONB NOT NULL,
    arguments_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'executed')),
    decided_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_tool_approvals_pending
    ON tool_approvals (chat_id, user_subject) WHERE status = 'pending';

-- 4. Room Artifacts, Versions, Postgres FTS & Processing Job Queue
CREATE TABLE IF NOT EXISTS room_artifacts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 255),
    mime_type TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('text', 'markdown', 'code', 'json', 'csv', 'log', 'html', 'svg', 'pdf', 'image')),
    current_version INTEGER NOT NULL DEFAULT 0 CHECK (current_version >= 0),
    size_bytes BIGINT NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    created_by TEXT NOT NULL,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_room_artifacts_active_name
    ON room_artifacts (room_id, name) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_room_artifacts_room ON room_artifacts (room_id) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_room_artifacts_deleted_at ON room_artifacts (deleted_at) WHERE deleted_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS room_artifact_versions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    artifact_id UUID NOT NULL REFERENCES room_artifacts(id) ON DELETE CASCADE,
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    pending_key TEXT,
    storage_key TEXT,
    thumb_key TEXT,
    extracted_key TEXT,
    content_sha256 TEXT,
    expected_size_bytes BIGINT NOT NULL CHECK (expected_size_bytes >= 0),
    expected_mime_type TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    page_count INTEGER,
    extraction_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    upload_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (upload_status IN ('pending', 'completing', 'uploaded', 'failed', 'expired')),
    processing_status TEXT NOT NULL DEFAULT 'queued'
        CHECK (processing_status IN ('queued', 'processing', 'ready', 'failed', 'skipped')),
    search_tsv TSVECTOR,
    change_summary TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    upload_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (artifact_id, version)
);
CREATE INDEX IF NOT EXISTS idx_artifact_versions_fts ON room_artifact_versions USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_artifact_versions_pending_expiry
    ON room_artifact_versions (upload_expires_at) WHERE upload_status = 'pending';

CREATE TABLE IF NOT EXISTS artifact_processing_jobs (
    id BIGSERIAL PRIMARY KEY,
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    artifact_id UUID NOT NULL REFERENCES room_artifacts(id) ON DELETE CASCADE,
    artifact_version_id UUID REFERENCES room_artifact_versions(id) ON DELETE CASCADE,
    job_type TEXT NOT NULL
        CHECK (job_type IN ('extract_pdf', 'generate_thumb', 'index_text', 'delete_vectors')),
    priority SMALLINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'failed', 'dead_letter')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_by TEXT,
    locked_at TIMESTAMPTZ,
    lease_expires_at TIMESTAMPTZ,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_jobs_claimable
    ON artifact_processing_jobs (priority DESC, run_after ASC, id ASC)
    WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS idx_jobs_stale_lease
    ON artifact_processing_jobs (lease_expires_at)
    WHERE status = 'running';

-- 5. Skills (SKILL.md) & Version History
CREATE TABLE IF NOT EXISTS skills (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug TEXT NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$'),
    name TEXT NOT NULL,
    description TEXT NOT NULL CHECK (char_length(description) <= 300),
    body_markdown TEXT NOT NULL,
    tags JSONB NOT NULL DEFAULT '[]'::jsonb,
    allowed_tools JSONB NOT NULL DEFAULT '[]'::jsonb,
    owner_subject TEXT NOT NULL REFERENCES user_profiles(subject),
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'group', 'org_wide')),
    is_org_curated BOOLEAN NOT NULL DEFAULT FALSE,
    current_version INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (owner_subject, slug)
);

CREATE TABLE IF NOT EXISTS skill_versions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    skill_id UUID NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    raw_skill_markdown TEXT NOT NULL,
    description TEXT NOT NULL,
    body_markdown TEXT NOT NULL,
    change_summary TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (skill_id, version)
);

CREATE TABLE IF NOT EXISTS skill_group_grants (
    skill_id UUID NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    okta_group TEXT NOT NULL,
    PRIMARY KEY (skill_id, okta_group)
);
CREATE INDEX IF NOT EXISTS idx_skill_group_grants_group ON skill_group_grants (okta_group);

CREATE TABLE IF NOT EXISTS room_skills (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    skill_id UUID NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    enabled_by TEXT NOT NULL,
    enabled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, skill_id)
);

-- 6. Internal MCP Servers & Per-User Encrypted Credentials
CREATE TABLE IF NOT EXISTS mcp_servers (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug TEXT UNIQUE,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    transport TEXT NOT NULL DEFAULT 'streamable_http' CHECK (transport IN ('streamable_http', 'sse')),
    auth_mode TEXT NOT NULL CHECK (auth_mode IN ('okta_passthrough', 'user_secret', 'none')),
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'org_wide')),
    owner_subject TEXT NOT NULL REFERENCES user_profiles(subject),
    is_org_catalog BOOLEAN NOT NULL DEFAULT FALSE,
    is_builtin_tracehound BOOLEAN NOT NULL DEFAULT FALSE,
    tool_policy JSONB NOT NULL DEFAULT '{"auto_approve_tools": [], "trust_readonly_hint": false}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_okta_passthrough_org_only
        CHECK (auth_mode <> 'okta_passthrough' OR is_org_catalog = TRUE)
);

CREATE TABLE IF NOT EXISTS room_mcp_servers (
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    mcp_server_id UUID NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
    enabled_by TEXT NOT NULL,
    enabled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, mcp_server_id)
);

CREATE TABLE IF NOT EXISTS user_mcp_credentials (
    user_subject TEXT NOT NULL REFERENCES user_profiles(subject) ON DELETE CASCADE,
    mcp_server_id UUID NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,
    encrypted_token BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_subject, mcp_server_id)
);

-- 7. Ephemeral Sandbox Sessions & Security Audit Log
CREATE TABLE IF NOT EXISTS sandbox_sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id UUID NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    chat_id UUID NOT NULL REFERENCES room_chats(id) ON DELETE CASCADE,
    user_subject TEXT NOT NULL,
    session_id UUID REFERENCES user_sessions(id) ON DELETE SET NULL,
    backend TEXT NOT NULL CHECK (backend IN ('k8s_agent_sandbox', 'k8s_pod', 'docker')),
    pod_or_container_id TEXT NOT NULL,
    runner_endpoint TEXT NOT NULL,
    encrypted_runner_token BYTEA NOT NULL,
    key_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('claiming', 'active', 'terminating', 'terminated')),
    last_active_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    idle_expires_at TIMESTAMPTZ NOT NULL,
    max_expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sandbox_sessions_active_user
    ON sandbox_sessions (user_subject) WHERE status IN ('claiming', 'active');
CREATE INDEX IF NOT EXISTS idx_sandbox_sessions_expiry
    ON sandbox_sessions (idle_expires_at, max_expires_at) WHERE status IN ('claiming', 'active');

CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGSERIAL PRIMARY KEY,
    actor_subject TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    request_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs (created_at DESC);
```

### 9.2 Worker Job Queue Claim (`FOR UPDATE SKIP LOCKED`) & PgBouncer Rules
- **Atomic Job Claim**:
  ```sql
  WITH next_job AS (
      SELECT id FROM artifact_processing_jobs
      WHERE status = 'queued' AND run_after <= now()
      ORDER BY priority DESC, run_after ASC, id ASC
      LIMIT 1
      FOR UPDATE SKIP LOCKED
  )
  UPDATE artifact_processing_jobs j
  SET status = 'running', attempts = attempts + 1,
      locked_by = $worker_id, locked_at = now(),
      started_at = COALESCE(started_at, now()),
      lease_expires_at = now() + interval '5 minutes'
  FROM next_job
  WHERE j.id = next_job.id
  RETURNING j.*;
  ```
- **Stale-Lease Reclaim** (periodic in `workbench-worker`):
  ```sql
  UPDATE artifact_processing_jobs
  SET status = CASE WHEN attempts >= max_attempts THEN 'dead_letter' ELSE 'queued' END,
      run_after = now() + (attempts * interval '30 seconds'),
      locked_by = NULL, locked_at = NULL, lease_expires_at = NULL,
      error = COALESCE(error, 'worker lease expired')
  WHERE status = 'running' AND lease_expires_at < now();
  ```
- **PgBouncer Compatibility**:
  1. `workbench-api` opens `psycopg_pool.AsyncConnectionPool(..., kwargs={"prepare_threshold": None})` to prevent `DuplicatePreparedStatement` errors under PgBouncer transaction pooling.
  2. `workbench-api` **never** uses session-level `pg_advisory_lock`. Only `workbench-worker` (connecting via a direct/session-mode Postgres DSN) uses `pg_try_advisory_lock(hashtext(...))` for GC and sandbox reaping.
  3. No DB transaction is ever held open across HTTP/RPC I/O (Okta, S3, vLLM, MCP, or Sandbox Runner).

---

## 10. Internal Python Contracts, `workbench.yaml` & Frontend SPA Architecture

### 10.1 Concrete Python Module Protocols (Parallel Implementation Contracts)

```python
# workbench/src/workbench/core/crypto.py
class EnvelopeCipher(Protocol):
    @property
    def active_key_id(self) -> str: ...
    def encrypt(self, plaintext: bytes, *, aad: bytes) -> tuple[str, bytes]: ...
    def decrypt(self, key_id: str, ciphertext: bytes, *, aad: bytes) -> bytes: ...

# workbench/src/workbench/auth/okta_bff.py
class AuthProvider(Protocol):
    async def build_authorize_url(self, return_to: str) -> str: ...
    async def handle_callback(self, code: str, state: str) -> AuthenticatedSession: ...
    async def get_valid_access_token(self, session: SessionRecord) -> str: ...
    async def revoke_session(self, session: SessionRecord) -> None: ...

# workbench/src/workbench/storage/blob_store.py
class BlobStore(Protocol):
    async def presign_put(
        self, key: str, *, content_length: int, content_type: str,
        content_md5: str | None = None, expires_seconds: int = 600,
    ) -> PresignedPut: ...
    async def presign_get(
        self, key: str, *, response_content_type: str,
        response_content_disposition: str, expires_seconds: int = 300,
    ) -> str: ...
    async def head_object(self, key: str) -> ObjectMetadata | None: ...
    async def get_range(self, key: str, start: int, end: int) -> bytes: ...
    async def get_bytes(self, key: str, max_bytes: int) -> bytes: ...
    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> str: ...
    async def copy_object(self, src_key: str, dst_key: str, *, content_type: str, content_disposition: str) -> None: ...
    async def delete_object(self, key: str) -> None: ...

# workbench/src/workbench/storage/room_vector_store.py
class RoomVectorStore(Protocol):
    async def ensure_collection(self) -> None: ...
    async def upsert_artifact_chunks(
        self, room_id: UUID, artifact_id: UUID, version: int, chunks: list[ArtifactChunk]
    ) -> None: ...
    async def delete_artifact_vectors(self, room_id: UUID, artifact_id: UUID) -> None: ...
    async def delete_room_vectors(self, room_id: UUID) -> None: ...
    async def search(
        self, room_id: UUID, query: str, *, artifact_ids: list[UUID] | None = None, limit: int = 8
    ) -> list[RoomSearchHit]: ...

# workbench/src/workbench/agent/skills.py
class SkillLoader(Protocol):
    def parse_skill_markdown(self, raw_markdown: str) -> ParsedSkill: ...
    def render_prompt_catalog(self, skills: list[SkillRecord]) -> str: ...
    def wrap_loaded_skill(self, skill: SkillRecord) -> str: ...

# workbench/src/workbench/agent/mcp_client.py
class MCPClientManager(Protocol):
    async def list_tools(self, server: MCPServerRecord, auth: CallerMCPAuth) -> list[MCPToolSpec]: ...
    async def call_tool(
        self, server: MCPServerRecord, auth: CallerMCPAuth, tool_name: str, arguments: dict[str, Any]
    ) -> MCPToolResult: ...

# workbench/src/workbench/sandbox/protocol.py
class SandboxManager(Protocol):
    async def claim(self, room_id: UUID, chat_id: UUID, user_subject: str, session_id: UUID | None) -> SandboxHandle: ...
    async def exec(
        self, handle: SandboxHandle, command: str, *, timeout_seconds: int = 60, max_output_bytes: int = 1_048_576
    ) -> AsyncIterator[SandboxExecEvent]: ...
    async def push_input_file(self, handle: SandboxHandle, rel_path: str, stream: AsyncIterator[bytes]) -> None: ...
    async def list_output_files(self, handle: SandboxHandle) -> list[SandboxFileInfo]: ...
    async def pull_output_file(self, handle: SandboxHandle, rel_path: str) -> AsyncIterator[bytes]: ...
    async def release(self, handle: SandboxHandle) -> None: ...
    async def reap_expired(self) -> int: ...

# workbench/src/workbench/agent/orchestrator.py
class AgentOrchestrator(Protocol):
    def run_turn(self, ctx: TurnContext, user_message: str, attached_artifact_ids: list[UUID]) -> AsyncIterator[SSEEvent]: ...
    def resume_after_approval(self, ctx: TurnContext, approval: ToolApprovalRecord) -> AsyncIterator[SSEEvent]: ...
```

### 10.2 Concrete Configuration Schema (`workbench/config/workbench.yaml`)

Uses Tracehound's `${VAR:-default}` YAML interpolation (`core/config.py`):

```yaml
app:
  environment: ${WORKBENCH_ENV:-development}      # development | staging | production
  public_origin: ${WORKBENCH_PUBLIC_ORIGIN:-http://localhost:8081}
  allowed_origins:
    - ${WORKBENCH_PUBLIC_ORIGIN:-http://localhost:8081}
  log_level: ${WORKBENCH_LOG_LEVEL:-INFO}
  log_json: true

auth:
  mode: ${WORKBENCH_AUTH_MODE:-none}              # okta_bff | none (dev only; blocked in prod)
  cookie_secure: ${WORKBENCH_COOKIE_SECURE:-false}
  cookie_name: ${WORKBENCH_COOKIE_NAME:-wb_session}  # prod: __Host-wb_session
  idle_timeout_hours: 12
  absolute_timeout_hours: 168
  admin_groups: ["workbench-admins"]
  okta:
    issuer: ${OKTA_ISSUER:-}                      # Custom Auth Server issuer matching Tracehound
    client_id: ${OKTA_CLIENT_ID:-}
    client_secret: ${OKTA_CLIENT_SECRET:-}
    redirect_uri: ${OKTA_REDIRECT_URI:-http://localhost:8081/v1/auth/callback}
    audience: ${OKTA_AUDIENCE:-api://tracehound}
    scopes: ["openid", "profile", "email", "offline_access", "groups"]
    ca_bundle_path: ${WORKBENCH_CA_BUNDLE:-}

encryption:
  active_key_id: ${WORKBENCH_ENCRYPTION_KEY_ID:-dev-k1}
  keys:
    dev-k1: ${WORKBENCH_ENCRYPTION_KEY:-}         # 32-byte base64 key (required in prod)

postgres:
  api_dsn: ${WORKBENCH_PG_API_DSN:-postgresql://workbench:workbench@workbench-postgres:5432/workbench}
  worker_dsn: ${WORKBENCH_PG_WORKER_DSN:-postgresql://workbench:workbench@workbench-postgres:5432/workbench}
  pool_min_size: 2
  pool_max_size: 20

qdrant:
  url: ${WORKBENCH_QDRANT_URL:-http://qdrant:6333}
  api_key: ${WORKBENCH_QDRANT_API_KEY:-}
  collection_name: workbench_room_artifacts

storage:
  backend: s3                                     # s3 | local_fs (unit tests only)
  endpoint_url: ${WORKBENCH_S3_ENDPOINT:-http://minio:9000}
  public_endpoint_url: ${WORKBENCH_S3_PUBLIC_ENDPOINT:-http://localhost:9000}
  bucket: ${WORKBENCH_S3_BUCKET:-workbench-artifacts}
  region: ${WORKBENCH_S3_REGION:-us-east-1}
  access_key_id: ${WORKBENCH_S3_ACCESS_KEY:-minioadmin}
  secret_access_key: ${WORKBENCH_S3_SECRET_KEY:-minioadmin}
  addressing_style: path
  ca_bundle_path: ${WORKBENCH_CA_BUNDLE:-}
  default_room_quota_bytes: 2147483648            # 2 GiB
  max_versions_per_artifact: 50
  soft_delete_retention_days: 30

tracehound:
  base_url: ${TRACEHOUND_BASE_URL:-http://api:8000}
  mcp_url: ${TRACEHOUND_MCP_URL:-http://api:8000/mcp}
  auth_mode: ${TRACEHOUND_AUTH_MODE:-none}        # okta_passthrough | api_key | none
  api_key: ${TRACEHOUND_API_KEY:-}
  ca_bundle_path: ${WORKBENCH_CA_BUNDLE:-}

models:
  embedding:
    provider: ${WORKBENCH_EMBED_PROVIDER:-openai_compatible}
    base_url: ${WORKBENCH_EMBED_BASE_URL:-http://vllm:8000/v1}
    api_key: ${WORKBENCH_EMBED_API_KEY:-EMPTY}
    model: ${WORKBENCH_EMBED_MODEL:-google/embeddinggemma-300m}
    dimensions: 768
    truncate_dimensions: true
    normalize_embeddings: true
    ca_bundle_path: ${WORKBENCH_CA_BUNDLE:-}
  llm:
    provider: ${WORKBENCH_LLM_PROVIDER:-openai_compatible}  # openai_compatible | gemini_ai_studio
    base_url: ${WORKBENCH_LLM_BASE_URL:-http://vllm:8000/v1}
    api_key: ${WORKBENCH_LLM_API_KEY:-EMPTY}
    model: ${WORKBENCH_LLM_MODEL:-Qwen/Qwen2.5-32B-Instruct}
    supports_vision: false
    max_tokens: 4096
    timeout_seconds: 120
    ca_bundle_path: ${WORKBENCH_CA_BUNDLE:-}

mcp:
  require_https: ${WORKBENCH_MCP_REQUIRE_HTTPS:-false}
  allowed_domains: ["api", "*.corp.internal"]
  allowed_ports: [443, 8000]                      # prod: [443]
  blocked_cidrs: ["169.254.0.0/16", "fe80::/10"]  # prod: add K8s Pod/Service/DB/Qdrant CIDRs
  allow_unauthenticated_custom: false
  call_timeout_seconds: 30
  max_response_bytes: 2097152

sandbox:
  enabled: ${WORKBENCH_SANDBOX_ENABLED:-true}
  backend: ${WORKBENCH_SANDBOX_BACKEND:-docker}   # k8s_agent_sandbox | k8s_pod | docker
  namespace: workbench-sandboxes
  runtime_class: gvisor
  warm_pool_name: workbench-sandbox-pool
  idle_timeout_minutes: 20
  max_lifetime_minutes: 120
  max_per_user: 2
  max_global: 200
  runner_client_cert_path: ${WORKBENCH_SANDBOX_CLIENT_CERT:-}
  runner_client_key_path: ${WORKBENCH_SANDBOX_CLIENT_KEY:-}
  runner_ca_bundle_path: ${WORKBENCH_SANDBOX_CA_BUNDLE:-}
  docker:
    host: ${WORKBENCH_DOCKER_HOST:-http://docker-socket-proxy:2375}
    image: tracehound-sandbox-runner:latest
    internal_network: workbench-sandbox-internal
```

### 10.3 Frontend SPA Architecture (`workbench/web/`)
- **Stack & Visual Design Parity**: React `^18.3.1`, TypeScript `^5.6.3`, Vite `^5.4.11`, Tailwind CSS `^3.4.15`. Reuses Tracehound `web/`'s visual language: `bg-slate-50`, `text-slate-900`, `indigo-*` primary accents, `rounded-xl border border-slate-200 bg-white` cards, dark slate monospace viewers (`.log-scroll`), crisp inline SVG icons, no heavy UI kit.
- **Top-Level Navigation & Routes**:
  - `/search` — Enterprise Search tab (Tracehound search bar, facet rail, grouped cards, log viewer, optional single-turn AI summary card, **"Pin to Room"** action on every card).
  - `/rooms` — Projects/Rooms directory (Mine / Shared with Me / Org-Wide tabs, Create Room modal).
  - `/rooms/:roomId` & `/rooms/:roomId/chats/:chatId` — 3-Pane Room Workspace:
    - **Left Rail**: Chats list, Room Artifacts list (with `thumb.webp` previews & direct S3 upload dropzone), Pinned Tracehound Docs, Room Settings/Members/Skills/MCP drawer.
    - **Center Pane**: Multi-turn Agent Chat (`EventSource`/fetch SSE consumer, inline clickable `[1]` citations to Tracehound docs & PDF page numbers, collapsible live Sandbox Terminal output, inline **HITL Tool Approval Card** with Approve/Deny + arguments diff, image/artifact attachment picker, Stop/Cancel button).
    - **Right Pane**: Artifact Viewer Drawer (version selector + diff/revert, Markdown/Code/JSON/CSV/Log viewers, Sandboxed HTML/SVG `<iframe srcDoc>` with Safe/Interactive toggle + warning badge, `pdf.js` viewer with page-jump from citations, full-res Image lightbox).
  - `/skills` — `SKILL.md` Registry (list, create/edit with live frontmatter validation, version history, Private / Okta Group / Org-Wide sharing).
  - `/mcp` — MCP Server Registry (Org-Curated Catalog + Custom Internal MCPs, per-user encrypted credential setup modal, live "Test Connection" button).
  - `/admin` — Admin-only view (Org MCP Catalog management, audit logs, active sandboxes).
- **API Client (`workbench/web/src/api/client.ts`)**:
  - Single fetch wrapper sending `credentials: "include"` and attaching `X-CSRF-Token` (cached from `/v1/auth/me` or `wb_csrf` cookie) on every `POST`/`PUT`/`PATCH`/`DELETE`.
  - Handles `401` by redirecting to `/v1/auth/login?return_to=<encoded_path>`.

### 10.4 Observability & Secret Redaction (`core/observability.py`)
- Matches Tracehound's `structlog` JSON logging + `REQUEST_ID_CTX`.
- Redaction processor scrubs `Authorization`, `Cookie`, `Set-Cookie`, `X-CSRF-Token`, Okta/MCP tokens, `session_token`, and S3 presigned URL query parameters (`X-Amz-Signature`, `X-Amz-Security-Token`, `X-Amz-Credential`) from all logs and exception traces.
- Prometheus `/metrics`: HTTP request latency/status, active SSE streams, LLM TTFT & token usage, MCP tool call latency/errors/SSRF blocks, S3 upload/processing job lag & DLQ depth, sandbox claim latency, active sandboxes, and reaper evictions.

---

## 11. Phased Delivery Plan, Local Toolchain & Parallel Workstreams

### 11.1 Phased Delivery Plan

| Phase | Scope | Acceptance Criteria |
| --- | --- | --- |
| **Phase 1: Foundation, Okta BFF, Search Bridge & Artifacts** | `workbench/` scaffold, Postgres DDL + `migrate` CLI, AES-256-GCM cipher, Okta OIDC BFF + CSRF + RBAC, Tracehound Search proxy, Rooms/Members/Groups/Pins CRUD, Nutanix S3/MinIO two-step presigned uploads + quotas, Sandboxed HTML/SVG + PDF (`pypdf` + Qdrant `workbench_room_artifacts`) + Image (`thumb.webp`) pipeline & SPA Search/Rooms/Viewers. | Employees log in via Okta BFF with CSRF protection, search Tracehound & pin docs, upload PDFs/images directly to S3 with quota/magic-byte enforcement, preview HTML/SVG safely without XSS, and run room-scoped PDF search with page citations. |
| **Phase 2: Multi-Turn Agent Chat, Skills & Internal MCPs** | Multi-turn tool-calling + vision LLM adapter (vLLM + Gemini), Control-Plane `AgentOrchestrator` + SSE protocol, built-in Tracehound MCP (auto-approved via `tool_policy`) + room artifact search, `SKILL.md` progressive disclosure, `httpx2` SSRF-pinned `MCPClientManager`, per-user encrypted `user_secret`, DB-backed multi-replica HITL approvals, AI artifact creation/versioning. | Engineers run grounded multi-turn chats combining Tracehound KB + room PDFs + custom skills + internal MCPs with clickable citations, multi-replica HITL approve/deny, and zero cross-user credential leakage. |
| **Phase 3: Code Execution Sandboxes (K8s Warm Pools + Docker Dev)** | Hardened `sandbox-image` + mTLS one-shot-claim `sandbox-runner`, `SandboxManager` (`k8s_agent_sandbox`, `k8s_pod`, `docker` `--internal` bridge), safe `/workspace/inputs/` & `/workspace/outputs/` sync (`O_NOFOLLOW`, caps, MIME re-classification), live SSE terminal streaming, 60s reaper. | Agent runs Python/bash inside an isolated zero-credential sandbox (`< 1s` warm claim), promotes outputs to Room Artifacts, blocks symlink/FIFO escapes and all egress, and never reuses sandboxes across turns/users. |
| **Phase 4: Enterprise Hardening & Helm Production Rollout** | `deploy/helm/tracehound-workbench/` (HPA, PDB, `restricted` PodSecurity, NetworkPolicies, `SandboxTemplate`/`SandboxWarmPool`, TLS/CA mounts, `ServiceMonitor`, `migrate` `initContainer`), `deploy/docker-compose/docker-compose.workbench.yml`, PgBouncer validation, 30-day soft-delete GC, Prometheus dashboards, `workbench rekey`. | Production Helm chart passes lint/manifest validation for 5,000 employees; single-VM `docker compose` dev parity verified. |

### 11.2 Parallel Implementation Workstreams (Zero File Collisions)
Once implementation begins, work splits cleanly across six non-overlapping module ownership boundaries:

| Workstream | Owned Paths | Key Contracts Honored |
| --- | --- | --- |
| **WS-1: Core, Storage & Migrations** | `workbench/pyproject.toml`, `workbench/config/`, `workbench/src/workbench/{cli.py,core/,storage/}` | §4.3 AES-GCM cipher, §5.1/5.4 `BlobStore` + `RoomVectorStore`, §9 Postgres DDL + PgBouncer pool, §10.2 `workbench.yaml` |
| **WS-2: Auth BFF, RBAC & Search Proxy** | `workbench/src/workbench/auth/`, `workbench/src/workbench/api/{app.py,auth.py,search_proxy.py,rooms.py,admin.py}` | §3.1/3.2 Tracehound proxy + Okta JWT, §4 Okta BFF + CSRF + refresh lease + RBAC matrix |
| **WS-3: Artifacts API & Media Worker** | `workbench/src/workbench/media/`, `workbench/src/workbench/api/artifacts.py` | §5.2–5.4 two-step presigned upload, magic-byte check, subprocess `pypdf`, Pillow bomb guard, `SKIP LOCKED` worker, GC |
| **WS-4: Agent Orchestrator, Skills & MCP** | `workbench/src/workbench/agent/`, `workbench/src/workbench/api/{chats.py,skills.py,mcp_servers.py}` | §3.3 Tracehound MCP `tool_policy`, §6 LLM adapter, SSE protocol, DB-backed HITL approvals, `SKILL.md`, `httpx2` SSRF transport |
| **WS-5: Sandbox Runner & Backends** | `workbench/sandbox-image/`, `workbench/src/workbench/sandbox/` | §7 mTLS + one-shot `/v1/claim`, `O_NOFOLLOW` sync, `k8s_agent_sandbox`/`k8s_pod`/`docker` backends, reaper |
| **WS-6: Frontend SPA & Deploy Assets** | `workbench/web/`, `workbench/Dockerfile`, `deploy/docker-compose/docker-compose.workbench.yml`, `deploy/helm/tracehound-workbench/` | §2.4 Nginx/CSP, §5.3 `<iframe srcDoc>` + `pdf.js`, §8 REST/SSE client, §10.3 SPA routes |

### 11.3 Local Development Toolchain Notes
Verified in the current development workspace:
- **Python & Package Manager**: `.venv/bin/python` is **Python 3.13.9** (managed by `~/.local/bin/uv` `v0.9.9`; no `pip` module in `.venv`). Install Workbench dependencies (`boto3`/`aioboto3`, `pypdf`, `kubernetes`, etc.) using `uv`.
- **Lint, Type-Check & Test**: `.venv/bin/pytest` (`9.2.0`, `pytest-asyncio 1.5.0`), `.venv/bin/ruff` (`0.17.6`, `line-length=100`, `select=["E","F","I","B","UP"]`), `.venv/bin/mypy` (`2.4.1`). Key runtime libs already cached/installed include `fastapi`, `uvicorn`, `pydantic`, `psycopg[binary,pool]`, `qdrant-client`, `mcp 2.3.0`, `httpx`, `httpx2`, `pyjwt`, `cryptography`, `pillow`, `structlog`, `tenacity`, `prometheus-client`, `sse-starlette`, `typer`, `fastembed`.
- **Node / Frontend (`workbench/web/`)**: Installed via nvm at `~/.nvm/versions/node/v22.17.0/bin` (`node v22.17.0`, `npm 11.8.0`, `npx`) — **not** on default `PATH`. Frontend commands must prefix:
  ```bash
  export PATH="$HOME/.nvm/versions/node/v22.17.0/bin:$PATH"
  ```
- **Docker & Kubernetes CLI**: `docker` (`29.1.2`) and `docker compose` (`v5.0.0`) are installed, but `/var/run/docker.sock` is **permission denied** in this environment; `helm` and `kubectl` are **not installed**. Validate Docker sandbox backends, Compose overlays, and Helm charts via mocked unit tests and YAML/template schema tests locally, and run live container/Helm integration in CI.
