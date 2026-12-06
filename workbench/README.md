# AI Workbench (Local-First Fast-GTM Edition)

**AI Workbench** is a standalone, local-first internal AI workspace delivering grounded enterprise search, multi-turn agents, versioned artifacts (Markdown, HTML/SVG, Code, CSV, PDFs, Images), reusable Skills, internal MCP integrations, and isolated Python execution to **5,000+ employees with zero databases and zero object storage to operate**.

---

## 1. Architecture & Zero-DB Fast-GTM Overview

Instead of operating a multi-tenant storage backend upfront, each employee's Rooms, Chats, Artifacts, Pinned Docs, Personal Skills, and custom MCP configs persist **locally in the browser (`IndexedDB` + `OPFS` via a dedicated Web Worker)**, backed by one-click Copy, single-file Download, and a unified human-readable + lossless **`.zip` Export/Import** format.

A single stateless container (`workbench-gateway`, `256–512 MiB` RAM) serves the React/Vite SPA over HTTPS and provides CORS-free, same-origin-guarded, SSRF-protected proxying to:
- Your on-prem OpenAI-compatible LLM API (`/gw/llm/v1/models`, `/gw/llm/v1/chat/completions`)
- A pluggable enterprise search backend (`/gw/search/*` — Tracehound in v1, swappable or disableable with zero UI rewrite)
- Approved internal Streamable HTTP MCP servers (`/gw/mcp/catalog/{server_id}` and feature-flagged `/gw/mcp/proxy`)

**Zero server-side state infrastructure in v1:**
- **Zero PostgreSQL / PgBouncer**
- **Zero S3 / MinIO / Nutanix Objects**
- **Zero Qdrant / vector database**
- **Zero background media worker pods**
- **Zero Okta BFF**
- **Zero code or Helm coupling to Tracehound** (the `workbench/` directory builds, runs, and deploys completely standalone)

```text
Employee Browser (HTTPS Secure Context)
  ├── Workbench SPA + IndexedDB (metadata, BM25 cache, client_id UUID)
  ├── Web Workers (OPFS binary store, pdf.js canvas/text extractor, OffscreenCanvas thumbnails)
  └── Null-Origin Sandboxed <iframe> (Pyodide WASM Worker — zero IndexedDB/OPFS/GW access)
         │
         │ HTTPS + Personal LLM Token + X-Workbench-Client-Id
         ▼
workbench-gateway (Single Stateless Container / K8s Deployment)
  ├── /gw/catalog     -> Read-only config/catalog.yaml (Models, Templates, Org Skills, Approved MCPs)
  ├── /gw/llm/v1/*    -> Allowlisted streaming passthrough to on-prem LLM API (zero token logging)
  ├── /gw/search/*    -> SearchBackendAdapter (v1: TracehoundSearchAdapter | none | custom)
  └── /gw/mcp/*       -> Server-resolved catalog MCPs + DNS-pinned SSRF-guarded custom proxy
```

---

## 2. Quickstart

### Option A: Local Development (Gateway + Vite Dev Server)

1. **Install Python gateway dependencies** (Python 3.11+):
   ```bash
   cd workbench
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[dev]"
   ```
2. **Start `workbench-gateway`** (point at your LLM and optional Tracehound URLs):
   ```bash
   export WORKBENCH_LLM_BASE_URL="http://127.0.0.1:8001"
   export WORKBENCH_SEARCH_PROVIDER="tracehound"          # or "none"
   export WORKBENCH_SEARCH_BASE_URL="http://10.0.10.25:8000"
   export WORKBENCH_SEARCH_AUTH_MODE="none"
   uvicorn workbench_gateway.app:create_app --factory --host 127.0.0.1 --port 8080 --reload
   ```
3. **Start the Vite SPA dev server** (proxies `/gw`, `/health`, and `/metrics` to `:8080`):
   ```bash
   cd workbench/web
   npm ci
   npm run dev
   ```
4. Open `http://localhost:5173` (browsers treat `http://localhost` as a Secure Context).

### Option B: Single-VM Standalone Docker Compose

1. Configure upstream URLs in `workbench/deploy/.env`:
   ```bash
   cd workbench/deploy
   cp .env.example .env
   # Edit WORKBENCH_LLM_BASE_URL and WORKBENCH_SEARCH_BASE_URL (e.g. http://<tracehound-vpn-ip>:8000)
   ```
2. **Localhost mode** (single container, `mem_limit: 512m`, `read_only: true`, `/tmp` tmpfs):
   ```bash
   docker compose up -d --build
   # Verify liveness & readiness:
   curl -fsS http://127.0.0.1:8080/health/live
   curl -fsS http://127.0.0.1:8080/health/ready
   ```
3. **Corporate VM pilot with HTTPS (`--profile tls-proxy`)**:
   Set `WORKBENCH_PUBLIC_HOST=workbench.corp.internal` and `WORKBENCH_TRUST_XFF=true` in `.env`, then launch with the optional Caddy HTTPS terminator:
   ```bash
   docker compose --profile tls-proxy up -d --build
   ```
   See `deploy/Caddyfile` to replace `tls internal` with your corporate PKI certificate and key.

---

## 3. HTTPS Secure Context Requirement (While Tracehound Stays Plain HTTP)

> **Critical Browser Requirement:** Modern browsers (Chrome, Edge, Firefox, Safari) disable **OPFS (`navigator.storage.getDirectory`)**, **`crypto.subtle` (SHA-256)**, **`navigator.clipboard` (one-click Copy)**, **Web Locks (`navigator.locks`)**, and **`navigator.storage.persist()`** on plain `http://<ip>` or `http://<hostname>` origins. Only `https://` and `http://localhost` qualify as Secure Contexts.

- **AI Workbench itself MUST be served over HTTPS** for non-localhost corporate users (via K8s TLS Ingress in production or `docker compose --profile tls-proxy` on a pilot VM).
- **Tracehound can stay on plain `http://<vpn-ip>:8000` over the corporate VPN with zero changes.** `workbench-gateway` terminates HTTPS from the employee's browser and calls Tracehound server-side over HTTP via `TracehoundSearchAdapter`. Because the browser only talks to Workbench's HTTPS origin, there are zero Mixed Content blocks and zero CORS issues.

---

## 4. Swapping Search Providers (`tracehound` vs `none` vs Custom Adapter)

Enterprise search is strictly decoupled behind `SearchBackendAdapter` and the normalized `/gw/search/*` contract (`capabilities`, `query`, `documents/{doc_id}`, `answer`, `feedback`). The frontend never hardcodes Tracehound URLs, payload schemas, or auth modes.

### Mode 1: Tracehound over Corporate VPN (v1 Default)

```yaml
# workbench/config/gateway.yaml
search:
  provider: "tracehound"
  display_name: "Enterprise Search"
  base_url: "http://10.0.10.25:8000"   # Plain HTTP + VPN IP explicitly permitted here
  timeout_seconds: 15
  auth:
    mode: "none"                       # v1 VPN-only (no employee search key needed)
```

### Mode 2: Disabled Search (`provider: none`)

To run AI Workbench as a purely local document/agent/MCP/Python workspace — or during a search platform transition — set:

```yaml
search:
  provider: "none"
```

`DisabledSearchAdapter` returns `enabled: false` from `/gw/search/capabilities`. The Search tab and enterprise search agent tools hide automatically with zero UI errors, while Rooms, local PDF/artifact BM25 search, Skills, MCPs, and Pyodide continue working normally.

### Mode 3: Swapping to a Future Search Platform (e.g., Glean, OpenSearch, Internal Search v2)

1. Implement a subclass of `SearchBackendAdapter` in `src/workbench_gateway/search/` mapping your backend's responses to `SearchCapabilitiesResponse`, `SearchQueryResponse`, and `DocumentContextResponse`.
2. Register the adapter name in the gateway factory and switch `search.provider`, `search.base_url`, and `search.auth.mode` (`none` | `static_api_key` | `user_bearer_passthrough`) in `gateway.yaml` (or Helm `values.yaml`).
3. **Zero frontend rewrite & zero broken rooms:** Existing citations and pinned documents store provider-neutral `canonicalUrl` and `excerptSnapshot`, so historical pins and chat citations remain readable and clickable even after retiring Tracehound.

---

## 5. Token & Security Model

### Personal LLM Tokens & Decoupled Client Identity
- Employees enter **one credential on Day 1**: their personal on-prem LLM API token (preserving per-user quotas, rate limits, and cost attribution in your LLM gateway).
- A persistent browser-generated **UUID v4 (`client_id`)** is stored independently of credentials and sent as `X-Workbench-Client-Id` for non-PII log correlation and soft fairness limiting. **Rotating or updating an expired API token never resets rooms, chats, or artifacts.**
- `X-Workbench-Client-Id` is strictly a correlation ID — never an auth secret and never a Prometheus metric label.
- Credentials live in an isolated `DeviceLocalStore` (`Session Only` default with cross-tab `BroadcastChannel` sync, or opt-in `Remember on This Device` with configurable TTL and one-click `Clear All Credentials`) that is structurally unreachable from `.zip` exports.
- `workbench-gateway` forwards `Authorization`, `X-MCP-Authorization`, and `X-Search-Authorization` strictly in memory and strips them from all structured logs, error responses, and metrics.

### Defense-in-Depth Browser & Gateway Isolation
1. **Strict Same-Origin Gateway Guard:** All `/gw/*` endpoints enforce same-origin `Origin` / `Sec-Fetch-Site` validation, explicitly **reject `Origin: null`**, return `Cache-Control: no-store`, and never emit `Access-Control-Allow-Origin: *`.
2. **Byte-0 CSP Sandboxed HTML/SVG Previews:** Untrusted HTML/SVG artifacts are stripped of `<meta http-equiv="Content-Security-Policy">` and `<base>`, wrapped with a strict CSP at byte 0, and rendered in `<iframe sandbox="">` (Safe Preview) or opt-in `<iframe sandbox="allow-scripts">` (Interactive Preview — never `allow-same-origin`).
3. **Null-Origin Pyodide Execution:** Python code runs inside a hidden `<iframe sandbox="allow-scripts">` (opaque `null` origin) hosting a dedicated Web Worker. The opaque origin blocks access to parent `IndexedDB`, `OPFS`, `sessionStorage`, and `/gw/*` (double-blocked by gateway `Origin: null` rejection). Files cross the boundary solely via `postMessage` (`ArrayBuffer` transferables).
4. **DNS-Pinned SSRF Protection for MCPs:** Org-catalog MCPs (`/gw/mcp/catalog/{server_id}`) resolve URLs exclusively server-side from `catalog.yaml`. Custom MCP proxying (`/gw/mcp/proxy`) is disabled by default (`mcp.allow_custom_urls: false`) and, when enabled, enforces `https://` only, strict domain suffix allowlists (`*.corp.internal`), port allowlist (`[443]`), IPv4-mapped IPv6 normalization, `follow_redirects=False`, `trust_env=False`, and `httpcore`-level DNS-to-TCP IP pinning.

---

## 6. Self-Hosted Pyodide & `pdf.js` Asset Setup (Zero-CDN / Air-Gapped)

To guarantee zero external CDN or PyPI requests on corporate VPNs:

- **`pdf.js` CMaps & Standard Fonts (Automatic):** `web/vite.config.ts` includes `copyPdfJsAssetsPlugin()`, which copies `node_modules/pdfjs-dist/cmaps` and `standard_fonts` into `dist/assets/pdfjs/` during `npm run build` (and serves them automatically in `npm run dev`).
- **Self-Hosted Pyodide Runtime & Scientific Wheels:** Run the deterministic asset fetcher before building, or pass `BUNDLE_PYODIDE=true` at Docker build time:

```bash
# Option 1: Pre-fetch locally into workbench/web/public/assets/pyodide/
# (downloads Pyodide 0.27.4 + numpy, pandas, matplotlib, pillow, pypdf, openpyxl + deps)
./workbench/scripts/fetch-pyodide-assets.sh

# Optional: point at an internal Artifactory/Nexus mirror
PYODIDE_VERSION=0.27.4 \
PYODIDE_BASE_URL=https://artifacts.corp.internal/pyodide/v0.27.4/full \
PYPI_INDEX_URL=https://artifacts.corp.internal/pypi/simple \
  ./workbench/scripts/fetch-pyodide-assets.sh

# Option 2: Bundle during Docker image build
docker build \
  --build-arg BUNDLE_PYODIDE=true \
  --build-arg PYODIDE_VERSION=0.27.4 \
  -t registry.corp.internal/ai-platform/ai-workbench:0.1.0 \
  ./workbench
```

The script validates SHA-256 checksums against `pyodide-lock.json`, registers pure-Python wheels (`pypdf`, `openpyxl`, `et-xmlfile`) into the local lockfile, and writes deterministic `SHA256SUMS` and `workbench-bundle.json` manifests.

---

## 7. Production Kubernetes Helm Rollout (5,000 Employees)

The independent chart lives at `workbench/deploy/helm/ai-workbench/` (zero dependency on Tracehound's Helm chart).

### 1. Prepare TLS Secret & Optional Corporate CA ConfigMap

```bash
kubectl create namespace ai-workbench

# Corporate root CA for outbound HTTPS LLM & MCP verification
kubectl -n ai-workbench create configmap corp-root-ca \
  --from-file=ca.crt=/path/to/corp-root-ca.pem

# HTTPS Ingress certificate for https://workbench.corp.internal
kubectl -n ai-workbench create secret tls workbench-tls \
  --cert=/path/to/workbench.crt \
  --key=/path/to/workbench.key
```

### 2. Deploy with Production Values

Edit `workbench/deploy/helm/ai-workbench/values-production.yaml` with your image tag, Search VPN IP/CIDR, LLM cluster CIDR, allowlisted internal MCP CIDRs, and organization `catalog` (models, templates, skills, approved MCPs), then deploy:

```bash
helm upgrade --install ai-workbench ./workbench/deploy/helm/ai-workbench \
  --namespace ai-workbench \
  -f ./workbench/deploy/helm/ai-workbench/values.yaml \
  -f ./workbench/deploy/helm/ai-workbench/values-production.yaml
```

### Production Operational Profile
- **Stateless Scaling:** HPA scales `2 → 8` replicas (`requests: 256Mi / 250m`, `limits: 512Mi / 1000m`) with `PodDisruptionBudget` (`minAvailable: 1`) and `topologySpreadConstraints`.
- **Hardened Pods:** `readOnlyRootFilesystem: true`, `runAsNonRoot: true` (`UID/GID 10001`), `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `/tmp` `emptyDir`, `automountServiceAccountToken: false`.
- **SSE-Safe Rolling Updates & Ingress:** `terminationGracePeriodSeconds: 60`, `lifecycle.preStop` (`sleep 5`), and Ingress annotations `proxy-buffering: "off"`, `proxy-read-timeout: "300"`, and `proxy-body-size: "25m"`.
- **Strict Egress `NetworkPolicy`:** Restricts pod egress strictly to CoreDNS (UDP/TCP 53), configured Search IP/CIDR + port, LLM cluster CIDR + port, and internal MCP CIDRs on port 443.
- **Observability:** Prometheus `ServiceMonitor` scrapes `/metrics` (proxy latency, upstream errors, SSRF blocks, rate-limit drops, and cardinality-safe unlabeled `workbench_active_clients_15m` / `workbench_active_clients_24h` gauges).

---

## 8. Phase 4 Evolution Path (Zero Frontend Rewrite)

Because Local-First v1 isolates all key integration seams behind narrow contracts, future capabilities drop in cleanly without re-architecting the SPA:

1. **Swap Enterprise Search (`SearchBackendAdapter`):** Replace Tracehound with any enterprise search API by adding one Python adapter and updating `gateway.yaml`.
2. **Server-Side Sandboxes (`ExecutionProvider` → `K8sSandboxExecutor`):** Add stateless `/gw/sandbox/*` backed by a Kubernetes `gVisor`/`Kata` `SandboxWarmPool` (default-deny egress, server-signed ephemeral `sandbox_token`) for `bash`, Node, and heavy Python jobs — still with zero Workbench database or S3.
3. **Optional Shared Team Rooms (`WorkspaceRepository` → `RemoteStorageAdapter`):** If live cross-device sync or Okta-group shared rooms are later required, plug a server-backed `RemoteStorageAdapter` (PostgreSQL + Nutanix Objects S3 + Okta BFF) behind the existing `WorkspaceRepository` interface while keeping `DeviceLocalStore` device-local.
