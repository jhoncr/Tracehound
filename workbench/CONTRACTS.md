# AI Workbench (Local-First Edition) — Cross-Module Contracts

This document defines the exact HTTP routes, headers, JSON schemas, and worker file ownership so all swarm workstreams integrate cleanly with zero drift.

## 1. Gateway HTTP API Contract (`workbench-gateway`)

All `/gw/*` endpoints:
- Are 100% stateless.
- Enforce same-origin `Origin` / `Sec-Fetch-Site` checks and **explicitly reject `Origin: null`**.
- Never emit `Access-Control-Allow-Origin: *`.
- Strip `Authorization`, `X-MCP-Authorization`, and `X-Search-Authorization` from all logs, error bodies, and metrics.
- Accept `X-Workbench-Client-Id: <uuid>` for correlation & soft fairness limiting (never used as auth, never a Prometheus label).
- Return `Cache-Control: no-store`.

### Endpoints

| Route | Method | Request / Headers | Response |
|---|---|---|---|
| `/health/live` | `GET` | — | `200 {"status": "ok"}` |
| `/health/ready` | `GET` | — | `200 {"status": "ready", "search_provider": "...", "search_reachable": true\|false\|null}` |
| `/metrics` | `GET` | — | Prometheus text exposition (unlabeled active client gauges `workbench_active_clients_15m`, `workbench_active_clients_24h`, latency, errors, SSRF blocks) |
| `/gw/catalog` | `GET` | — | `GatewayCatalogResponse` (see `workbench/web/src/types/contracts.ts` & `api.ts`; includes `supports_stream_usage` and org skill `files[]` manifest) |
| `/gw/catalog/skills/{slug}/{path:path}` | `GET` | Same-origin guarded; canonical relative path only (rejects `..`, symlinks, absolute paths) | Lazy read-only fetch of Org-Curated `SKILL.md` and bundled `references/`, `templates/`, `scripts/` files |
| `/assets/pyodide/*` | `GET` | Static read-only Pyodide WASM/wheel assets | `Access-Control-Allow-Origin: *`, `Cross-Origin-Resource-Policy: cross-origin`, `Cache-Control: public, max-age=31536000, immutable` (NEVER emitted on `/gw/*` or SPA HTML) |
| `/gw/search/capabilities` | `GET` | Optional `X-Search-Authorization` | `SearchCapabilitiesResponse` |
| `/gw/search/query` | `POST` | JSON `SearchQueryRequest` (cap 256 KiB) | `SearchQueryResponse` |
| `/gw/search/documents/{doc_id:path}` | `GET` | Query: `chunk_index?`, `window=2` | `DocumentContextResponse` (rejects traversal/admin paths) |
| `/gw/search/answer` | `POST` | JSON `SearchAnswerRequest` (cap 256 KiB) | `text/event-stream` (`X-Accel-Buffering: no`) when `stream: true`, else JSON `SearchAnswerResponse`; `501` if disabled/unsupported |
| `/gw/search/feedback` | `POST` | JSON `SearchFeedbackRequest` (cap 256 KiB) | `202 {"status": "recorded"}` or `202 {"status": "ignored"}` if unsupported |
| `/gw/llm/v1/models` | `GET` | `Authorization: Bearer <token>` | Upstream OpenAI `/v1/models` JSON passthrough |
| `/gw/llm/v1/chat/completions` | `POST` | `Authorization: Bearer <token>`, body cap 20 MiB | Upstream OpenAI `/v1/chat/completions` streaming SSE (`X-Accel-Buffering: no`) or JSON passthrough |
| `/gw/mcp/catalog/{server_id}` | `POST`, `GET`, `DELETE` | Optional `X-MCP-Authorization`, `Mcp-Session-Id`, `MCP-Protocol-Version`, `Accept`, `Last-Event-ID` | Streamable HTTP passthrough to server-side catalog URL; forwards `Mcp-Session-Id` & `MCP-Protocol-Version` bidirectionally |
| `/gw/mcp/proxy` | `POST`, `GET`, `DELETE` | `X-MCP-Target-Url`, optional `X-MCP-Authorization`, MCP headers, 2 MiB req/resp cap | `403` when `mcp.allow_custom_urls == false`; full DNS-pinned SSRF validation, `follow_redirects=False`, `trust_env=False` |
| `/*` | `GET` | — | Static SPA bundle (`index.html` fallback) + strict CSP + `X-Frame-Options: DENY` + `Referrer-Policy: no-referrer` + `immutable` cache on `/assets/*` |

## 2. Worker Ownership Boundaries (Zero Overlap)

- **`gateway`**:
  - `workbench/src/workbench_gateway/**`
  - `workbench/tests/test_gateway_*.py`
- **`storage`**:
  - `workbench/web/src/api/gatewayClient.ts`
  - `workbench/web/src/storage/**`
  - `workbench/web/src/workers/**`
  - `workbench/web/src/utils/exportCopy.ts`
  - `workbench/web/src/__tests__/{storage,bm25,zipArchive}.test.ts`
- **`agent`**:
  - `workbench/web/src/security/**`
  - `workbench/web/src/agent/**`
  - `workbench/web/public/pyodide-sandbox.html`
  - `workbench/web/src/__tests__/{security,agentLoop,mcpAndSkills,pyodideHost}.test.ts`
- **`frontend`**:
  - `workbench/web/src/components/**`
  - `workbench/web/src/viewers/**`
  - `workbench/web/src/pages/**`
  - `workbench/web/src/context/**`
  - `workbench/web/src/utils/{diff,format}.ts`
  - `workbench/web/src/App.tsx`
  - `workbench/web/src/main.tsx`
  - `workbench/web/src/__tests__/ui.test.tsx`
- **`infra`**:
  - `workbench/Dockerfile`
  - `workbench/deploy/**`
  - `workbench/scripts/**`
  - `workbench/README.md`
  - `workbench/tests/test_deploy_manifests.py`

## 3. Exact Cross-Module Exports Expected by Frontend & Agent

### From `storage` worker:
1. `workbench/web/src/api/gatewayClient.ts`:
   - `export class TokenExpiredError extends Error`
   - `export class GatewayHttpError extends Error { status: number; code?: string; detail: string }`
   - `export class GatewayClient` constructed with `(deviceStore: DeviceLocalStore)` and methods:
     - `getCatalog(signal?: AbortSignal): Promise<GatewayCatalogResponse>`
     - `getSearchCapabilities(signal?: AbortSignal): Promise<SearchCapabilitiesResponse>`
     - `searchQuery(req: SearchQueryRequest, signal?: AbortSignal): Promise<SearchQueryResponse>`
     - `getDocumentContext(externalDocId: string, opts?: { chunkIndex?: number; window?: number; signal?: AbortSignal }): Promise<DocumentContextResponse>`
     - `streamSearchAnswer(req: SearchAnswerRequest, handlers: { onDelta?: (text: string) => void; onCitations?: (c: SearchAnswerCitation[]) => void; onDone?: (resp: SearchAnswerResponse) => void }, signal?: AbortSignal): Promise<SearchAnswerResponse>`
     - `submitSearchFeedback(req: SearchFeedbackRequest, signal?: AbortSignal): Promise<void>`
     - `listLlmModels(overrideToken?: string, signal?: AbortSignal): Promise<Array<{ id: string; owned_by?: string }>>`
     - `streamChatCompletion(body: Record<string, unknown>, onEvent: (chunk: Record<string, unknown>) => void, signal?: AbortSignal): Promise<void>`
     - `mcpRequest(target: { kind: "catalog"; serverId: string } | { kind: "custom"; url: string; serverId: string }, init: { method: "POST" | "GET" | "DELETE"; body?: string; sessionId?: string; protocolVersion?: string; accept?: string; signal?: AbortSignal }): Promise<Response>`
2. `workbench/web/src/storage/deviceLocalStore.ts`:
   - `export class BrowserDeviceLocalStore implements DeviceLocalStore`
   - `export function createDeviceLocalStore(): DeviceLocalStore`
3. `workbench/web/src/storage/indexedDbOpfsAdapter.ts`:
   - `export class IndexedDBOPFSAdapter implements WorkspaceRepository`
   - `export function createWorkspaceRepository(deviceStore: DeviceLocalStore): WorkspaceRepository`
4. `workbench/web/src/storage/roomBm25.ts`:
   - `export class RoomSearchManager` (constructed with `(repo: WorkspaceRepository, deviceStore: DeviceLocalStore)`):
     - `indexArtifact(roomId: string, artifact: Artifact, textOrPages: string | string[]): Promise<void>`
     - `removeArtifact(roomId: string, artifactId: string): Promise<void>`
     - `rebuildRoomIndex(roomId: string): Promise<void>`
     - `searchRoom(roomId: string, query: string, limit?: number): Promise<LocalSearchHit[]>`
     - `tokenizeCodeAndLog(text: string): string[]`
5. `workbench/web/src/storage/mediaPipeline.ts`:
   - `export const MEDIA_LIMITS` (`TEXT_MAX_BYTES = 10 * 1024 * 1024`, `HTML_MAX_BYTES = 10 * 1024 * 1024`, `PDF_MAX_BYTES = 50 * 1024 * 1024`, `PDF_MAX_PAGES = 500`, `IMAGE_MAX_BYTES = 15 * 1024 * 1024`, `SCANNED_PDF_AVG_CHARS = 20`)
   - `export function detectArtifactKind(name: string, mimeType: string): ArtifactKind`
   - `export async function ingestUploadedFile(repo: WorkspaceRepository, searchManager: RoomSearchManager, opts: IngestFileOptions): Promise<Artifact>`
6. `workbench/web/src/storage/zipArchive.ts`:
   - `export async function exportRoomZip(repo: WorkspaceRepository, roomId: string): Promise<Blob>`
   - `export async function exportWorkspaceZip(repo: WorkspaceRepository): Promise<Blob>`
   - `export async function inspectZipArchive(file: File | Blob | Uint8Array): Promise<ZipImportPreview>`
   - `export async function importZipArchive(repo: WorkspaceRepository, searchManager: RoomSearchManager, file: File | Blob | Uint8Array, options: ZipImportOptions): Promise<{ importedRoomIds: string[]; importedSkillCount: number; importedMcpCount: number }>`
7. `workbench/web/src/utils/exportCopy.ts`:
   - `export async function copyTextToClipboard(text: string): Promise<boolean>`
   - `export function downloadBlob(blob: Blob, filename: string): void`
   - `export function formatChatAsShareableSummary(room: Room, chat: Chat, messages: Message[], pinnedDocs: PinnedDoc[]): string`

### From `agent` worker:
1. `workbench/web/src/security/sandboxHtml.ts`:
   - `export const INTERACTIVE_HTML_CSP: string`
   - `export const STATIC_HTML_CSP: string`
   - `export function getIframeSandboxAttr(interactive: boolean): "" | "allow-scripts"`
   - `export function buildSandboxedSrcDoc(rawMarkup: string, kind: "html" | "svg", interactive: boolean): string`
2. `workbench/web/src/security/safeMarkdown.ts`:
   - `export function isSafeLinkUrl(url: string): boolean` (allows only `https:`, `http:`, `mailto:`)
   - `export function sanitizeHref(url: string): string | null`
3. `workbench/web/src/security/pyodideSandboxHost.ts`:
   - `export class PyodideIframeExecutor implements ExecutionProvider` (constructor `(opts?: { pyodideBaseUrl?: string; idleTeardownMs?: number })`)
4. `workbench/web/src/agent/skills.ts`:
   - `export interface ParsedSkillFrontmatter { name?: string; slug?: string; description?: string; body: string }`
   - `export function parseSkillMarkdown(markdown: string): ParsedSkillFrontmatter`
   - `export function buildSkillIndexPrompt(orgSkills: OrgSkill[], personalSkills: PersonalSkill[], enabledIds: string[]): string`
   - `export function resolveSkillBySlug(slug: string, orgSkills: OrgSkill[], personalSkills: PersonalSkill[]): { slug: string; name: string; description: string; bodyMarkdown: string; scope: "org" | "personal" } | null`
5. `workbench/web/src/agent/mcpClient.ts`:
   - `export interface McpToolDefinition { name: string; description?: string; inputSchema?: Record<string, unknown>; annotations?: { readOnlyHint?: boolean; destructiveHint?: boolean }; serverId: string; serverName: string; isCatalog: boolean; autoApprove: boolean }`
   - `export class WorkbenchMcpClient` (constructed with `(gateway: GatewayClient)`) with:
     - `listTools(server: { kind: "catalog"; config: OrgMcpServer } | { kind: "custom"; config: PersonalMcpServer }, signal?: AbortSignal): Promise<McpToolDefinition[]>`
     - `callTool(server: { kind: "catalog"; config: OrgMcpServer } | { kind: "custom"; config: PersonalMcpServer }, toolName: string, args: Record<string, unknown>, signal?: AbortSignal): Promise<{ text: string; isError: boolean }>`
     - `shouldAutoApprove(tool: McpToolDefinition): boolean`
6. `workbench/web/src/agent/contextBudget.ts`:
   - `export interface ContextBudgetSnapshot { usedTokens: number; maxTokens: number; percent: number; prunedToolOutputs: number; droppedMessages: number }`
   - `export function estimateTokens(text: string): number`
   - `export function computeContextBudget(messages: Array<{ role: string; content: unknown }>, maxContextTokens: number, maxOutputTokens: number): ContextBudgetSnapshot`
7. `workbench/web/src/agent/agentLoop.ts`:
   - `export interface AgentTurnOptions { room: Room; chat: Chat; userPrompt: string; model: DiscoveredModel; catalog: GatewayCatalogResponse; searchCapabilities: SearchCapabilitiesResponse; repo: WorkspaceRepository; deviceStore: DeviceLocalStore; gateway: GatewayClient; searchManager: RoomSearchManager; executor: ExecutionProvider; attachedArtifactIds: string[]; maxSteps?: number; signal?: AbortSignal; onAssistantDraft?: (draft: Partial<Message>) => void; onBudgetUpdate?: (budget: ContextBudgetSnapshot) => void; onApprovalRequested?: (approval: PendingApproval) => Promise<"approved" | "denied">; onArtifactCreated?: (artifact: Artifact) => void; onTokenExpired?: () => void }`
   - `export interface AgentTurnResult { assistantMessage: Message; pausedReason?: "max_steps" | "token_expired" | "aborted" | "error"; budget: ContextBudgetSnapshot }`
   - `export async function runAgentTurn(opts: AgentTurnOptions): Promise<AgentTurnResult>`
   - `export async function reconcileStaleApprovals(repo: WorkspaceRepository, roomId: string, currentTabSessionId: string): Promise<number>`
