/**
 * Canonical shared contracts for AI Workbench (Local-First Edition).
 *
 * Defines:
 *  - Gateway HTTP payloads (/gw/catalog, /gw/search/*, /gw/llm/v1/*, /gw/mcp/*)
 *  - Domain entities & WorkspaceRepository (future RemoteStorageAdapter seam)
 *  - DeviceLocalStore (always device-local: client_id, credentials, BM25 cache)
 *  - Media pipeline & local BM25 search results
 *  - Unified .zip export/import preview & options
 *  - Agent loop, Skills, MCP & ExecutionProvider (Pyodide -> K8s sandbox seam)
 */

// ---------------------------------------------------------------------------
// Gateway Catalog & Capabilities
// ---------------------------------------------------------------------------

export interface ModelCapabilityOverride {
  id: string;
  display_name?: string;
  context_window: number;
  default_max_tokens: number;
  supports_vision: boolean;
  supports_tools: boolean;
  supports_reasoning: boolean;
  supports_stream_usage?: boolean;
  recommended?: boolean;
}

export interface RoomTemplate {
  id: string;
  name: string;
  description: string;
  icon?: string;
  default_search_scope: string[];
  enabled_skill_slugs: string[];
  system_instructions: string;
}

export interface OrgSkillFileEntry {
  relative_path: string;
  size_bytes: number;
  mime_type: string;
  executable_in_pyodide: boolean;
}

export interface OrgSkill {
  slug: string;
  name: string;
  description: string;
  tags: string[];
  body_markdown: string;
  files?: OrgSkillFileEntry[];
}

export interface OrgMcpServer {
  id: string;
  name: string;
  description: string;
  auth_mode: "none" | "user_bearer";
  trust_readonly_hint: boolean;
  auto_approve_tools: string[];
  // Note: Target URL is resolved strictly server-side from catalog.yaml
}

export interface GatewayCatalogResponse {
  app: {
    name: string;
    token_portal_url: string;
    token_portal_label: string;
    pyodide_base_url: string;
    default_token_ttl_days: number;
  };
  models: {
    default_capabilities: Omit<ModelCapabilityOverride, "id" | "display_name" | "recommended">;
    overrides: ModelCapabilityOverride[];
  };
  room_templates: RoomTemplate[];
  skills: OrgSkill[];
  mcp_servers: OrgMcpServer[];
  mcp_policy: {
    allow_custom_urls: boolean;
    allowed_domains: string[];
    allowed_ports: number[];
    require_https: boolean;
  };
}

export interface DiscoveredModel {
  id: string;
  displayName: string;
  contextWindow: number;
  defaultMaxTokens: number;
  supportsVision: boolean;
  supportsTools: boolean;
  supportsReasoning: boolean;
  supportsStreamUsage?: boolean;
  recommended: boolean;
  source: "gateway" | "catalog";
}

// ---------------------------------------------------------------------------
// Normalized Enterprise Search (/gw/search/*)
// ---------------------------------------------------------------------------

export interface SearchSourceInfo {
  name: string;
  source_type: string;
  status: string;
  document_count?: number;
  last_synced_at?: string | null;
}

export interface SearchCapabilitiesResponse {
  enabled: boolean;
  provider: string;
  display_name: string;
  requires_user_token: boolean;
  supports_answer: boolean;
  supports_feedback: boolean;
  sources: SearchSourceInfo[];
}

export interface SearchQueryRequest {
  query: string;
  source_types?: string[];
  filters?: Record<string, string | string[]>;
  date_from?: string | null;
  date_to?: string | null;
  limit?: number;
  group_by_doc?: boolean;
  group_size?: number;
}

export interface SearchSnippet {
  chunk_index: number;
  total_chunks: number;
  chunk_type: "prose" | "log";
  text: string;
  score: number;
}

export interface SearchHit {
  provider: string;
  external_doc_id: string;
  source_type: string;
  external_id: string;
  title: string;
  canonical_url: string;
  updated_at?: string | null;
  score: number;
  excerpt_snapshot: string;
  metadata: Record<string, unknown>;
  snippets: SearchSnippet[];
}

export interface SearchQueryResponse {
  provider: string;
  query: string;
  took_ms: number;
  total_returned: number;
  results: SearchHit[];
}

export interface DocumentChunk {
  chunk_index: number;
  total_chunks: number;
  chunk_type: "prose" | "log";
  text: string;
  title?: string;
  url?: string;
  source_type?: string;
  metadata?: Record<string, unknown>;
}

export interface DocumentContextResponse {
  provider: string;
  external_doc_id: string;
  title?: string;
  canonical_url?: string;
  source_type?: string;
  chunks: DocumentChunk[];
}

export interface SearchAnswerRequest {
  query: string;
  source_types?: string[];
  filters?: Record<string, string | string[]>;
  date_from?: string | null;
  date_to?: string | null;
  limit?: number;
  stream?: boolean;
}

export interface SearchAnswerCitation {
  index: number;
  provider: string;
  external_doc_id: string;
  title: string;
  canonical_url: string;
  source_type: string;
  chunk_index: number;
}

export interface SearchAnswerResponse {
  provider: string;
  query: string;
  answer: string;
  citations: SearchAnswerCitation[];
  model?: string;
  took_ms?: number;
}

export interface SearchFeedbackRequest {
  query: string;
  signal: "positive" | "negative" | "helpful" | "not_helpful";
  external_doc_id?: string | null;
  comment?: string | null;
}

// ---------------------------------------------------------------------------
// Domain Entities (WorkspaceRepository Seam)
// ---------------------------------------------------------------------------

export type ArtifactKind = "text" | "markdown" | "code" | "json" | "csv" | "log" | "html" | "svg" | "pdf" | "image";

export interface Room {
  id: string;
  name: string;
  description: string;
  systemInstructions: string;
  defaultSearchScope: string[];
  enabledSkillIds: string[];
  enabledMcpIds: string[];
  autoRunPython: boolean;
  createdAt: string;
  updatedAt: string;
}

export interface PendingApproval {
  id: string;
  toolCallId: string;
  serverId?: string;
  serverName?: string;
  toolName: string;
  argumentsJson: string;
  kind: "mcp" | "python";
  createdAt: string;
  tabSessionId: string;
  status: "pending" | "approved" | "denied" | "cancelled_reload";
}

export interface Chat {
  id: string;
  roomId: string;
  title: string;
  modelId?: string;
  attachedArtifactIds: string[];
  pendingApproval?: PendingApproval | null;
  createdAt: string;
  updatedAt: string;
}

export interface Citation {
  id: string;
  kind: "enterprise" | "artifact";
  provider: string; // e.g. "tracehound" or "local-artifact"
  externalDocId: string; // external_doc_id or artifactId
  title: string;
  canonicalUrl: string;
  excerptSnapshot: string;
  sourceType?: string;
  pageNumber?: number;
  lineStart?: number;
  lineEnd?: number;
  chunkIndex?: number;
}

export interface ToolCallRecord {
  id: string;
  name: string;
  argumentsJson: string;
  status: "pending_approval" | "running" | "completed" | "denied" | "error" | "cancelled";
  resultPreview?: string;
  truncated?: boolean;
  durationMs?: number;
  serverName?: string;
  stdout?: string;
  stderr?: string;
  producedArtifactIds?: string[];
}

export interface Message {
  id: string;
  chatId: string;
  seq: number;
  role: "user" | "assistant" | "system" | "tool";
  content: string;
  reasoningContent?: string;
  model?: string;
  ragOnlyMode?: boolean;
  citations: Citation[];
  toolCalls: ToolCallRecord[];
  attachedArtifactIds: string[];
  producedArtifactIds: string[];
  partial?: boolean;
  errorMessage?: string;
  createdAt: string;
}

export interface Artifact {
  id: string;
  roomId: string;
  name: string;
  mimeType: string;
  kind: ArtifactKind;
  currentVersion: number;
  sha256: string;
  sizeBytes: number;
  pageCount?: number;
  isScannedPdf?: boolean;
  width?: number;
  height?: number;
  hasThumbnail?: boolean;
  createdBy: "user" | "agent" | "python" | "import";
  createdAt: string;
  updatedAt: string;
}

export interface ArtifactVersion {
  id: string;
  artifactId: string;
  roomId: string;
  version: number;
  sha256: string;
  sizeBytes: number;
  mimeType: string;
  pageCount?: number;
  isScannedPdf?: boolean;
  changeSummary: string;
  createdBy: "user" | "agent" | "python" | "import";
  createdAt: string;
}

export interface PinnedDoc {
  id: string;
  roomId: string;
  provider: string;
  externalDocId: string;
  title: string;
  sourceType: string;
  canonicalUrl: string;
  excerptSnapshot: string;
  note: string;
  pinnedAt: string;
}

export interface PersonalSkill {
  id: string;
  slug: string;
  name: string;
  description: string;
  bodyMarkdown: string;
  updatedAt: string;
}

export interface PersonalSkillFile {
  id: string;
  skillId: string;
  relativePath: string;
  mimeType: string;
  sha256: string;
  sizeBytes: number;
  executableInPyodide: boolean;
  updatedAt: string;
}

export interface SavePersonalSkillFileInput {
  skillId: string;
  relativePath: string;
  mimeType?: string;
  data: Blob | ArrayBuffer | Uint8Array | string;
}

export interface PersonalMcpServer {
  id: string;
  name: string;
  url: string;
  authMode: "none" | "user_bearer";
  updatedAt: string;
}

// ---------------------------------------------------------------------------
// WorkspaceRepository Interface (Future Server-Sync Seam)
// Note: Binary content & thumbnails are opaque Blobs/ArrayBuffers;
// opfsPath is NEVER leaked across this interface.
// ---------------------------------------------------------------------------

export interface CreateRoomInput {
  name: string;
  description?: string;
  systemInstructions?: string;
  defaultSearchScope?: string[];
  enabledSkillIds?: string[];
  enabledMcpIds?: string[];
  autoRunPython?: boolean;
}

export interface SaveArtifactInput {
  roomId: string;
  name: string;
  mimeType: string;
  kind?: ArtifactKind;
  data: Blob | ArrayBuffer | Uint8Array | string;
  changeSummary?: string;
  createdBy: "user" | "agent" | "python" | "import";
  artifactId?: string;
  pageCount?: number;
  isScannedPdf?: boolean;
  width?: number;
  height?: number;
  thumbnailBlob?: Blob | null;
}

export interface StorageHealthInfo {
  persisted: boolean;
  usageBytes: number;
  quotaBytes: number;
  percentUsed: number;
  warningAt70Pct: boolean;
  isLikelyPrivateMode: boolean;
  storageBackend: "opfs" | "idb-fallback";
}

export interface WorkspaceRepository {
  // Rooms
  listRooms(): Promise<Room[]>;
  getRoom(roomId: string): Promise<Room | null>;
  createRoom(input: CreateRoomInput): Promise<Room>;
  updateRoom(roomId: string, patch: Partial<Omit<Room, "id" | "createdAt">>): Promise<Room>;
  deleteRoom(roomId: string): Promise<void>;

  // Chats & Messages
  listChats(roomId: string): Promise<Chat[]>;
  getChat(chatId: string): Promise<Chat | null>;
  createChat(roomId: string, title?: string, modelId?: string): Promise<Chat>;
  updateChat(chatId: string, patch: Partial<Omit<Chat, "id" | "roomId" | "createdAt">>): Promise<Chat>;
  deleteChat(chatId: string): Promise<void>;
  listMessages(chatId: string): Promise<Message[]>;
  appendMessage(message: Omit<Message, "id" | "seq" | "createdAt"> & { id?: string; createdAt?: string }): Promise<Message>;
  updateMessage(messageId: string, patch: Partial<Omit<Message, "id" | "chatId" | "seq">>): Promise<Message>;
  forkChat?(chatId: string, upToSeq: number, title?: string): Promise<Chat>;
  truncateChatMessagesAfter?(chatId: string, maxSeqInclusive: number): Promise<number>;

  // Artifacts & Versions (opaque binary payloads — never opfsPath)
  listArtifacts(roomId: string): Promise<Artifact[]>;
  getArtifact(artifactId: string): Promise<Artifact | null>;
  listArtifactVersions(artifactId: string): Promise<ArtifactVersion[]>;
  saveArtifactVersion(input: SaveArtifactInput): Promise<{ artifact: Artifact; version: ArtifactVersion; deduplicated: boolean }>;
  revertArtifactVersion(artifactId: string, targetVersion: number, changeSummary?: string): Promise<{ artifact: Artifact; version: ArtifactVersion }>;
  deleteArtifact(artifactId: string): Promise<void>;
  readArtifactBlob(artifactId: string, version?: number): Promise<Blob | null>;
  readArtifactText(artifactId: string, version?: number): Promise<string | null>;
  readArtifactThumbnail(artifactId: string): Promise<Blob | null>;

  // Pinned Docs (provider-neutral)
  listPinnedDocs(roomId: string): Promise<PinnedDoc[]>;
  pinDoc(doc: Omit<PinnedDoc, "id" | "pinnedAt">): Promise<PinnedDoc>;
  updatePinnedDocNote(pinId: string, note: string): Promise<PinnedDoc>;
  unpinDoc(pinId: string): Promise<void>;

  // Personal Skills & Bundled Skill Files (OPFS-backed, <= 1 MB/file, <= 5 MB/bundle)
  listPersonalSkills(): Promise<PersonalSkill[]>;
  savePersonalSkill(skill: Omit<PersonalSkill, "id" | "updatedAt"> & { id?: string }): Promise<PersonalSkill>;
  deletePersonalSkill(skillId: string): Promise<void>;
  listPersonalSkillFiles?(skillId: string): Promise<PersonalSkillFile[]>;
  savePersonalSkillFile?(input: SavePersonalSkillFileInput): Promise<PersonalSkillFile>;
  readPersonalSkillFileBlob?(skillId: string, relativePath: string): Promise<Blob | null>;
  readPersonalSkillFileText?(skillId: string, relativePath: string): Promise<string | null>;
  deletePersonalSkillFile?(skillId: string, relativePath: string): Promise<void>;

  // Personal MCP Servers
  listPersonalMcpServers(): Promise<PersonalMcpServer[]>;
  savePersonalMcpServer(server: Omit<PersonalMcpServer, "id" | "updatedAt"> & { id?: string }): Promise<PersonalMcpServer>;
  deletePersonalMcpServer(serverId: string): Promise<void>;

  // Health & Maintenance
  getStorageHealth(): Promise<StorageHealthInfo>;
  sweepOrphanBlobs(): Promise<number>;
  subscribeChanges(listener: (event: WorkspaceSyncEvent) => void): () => void;
}

export interface WorkspaceSyncEvent {
  type: "rooms" | "chats" | "messages" | "artifacts" | "pins" | "skills" | "mcp" | "all";
  roomId?: string;
  chatId?: string;
  sourceTabId: string;
}

// ---------------------------------------------------------------------------
// DeviceLocalStore Interface (Always Device-Local — Never Exported)
// ---------------------------------------------------------------------------

export type TokenPersistenceMode = "session" | "device";

export interface StoredCredentialRecord {
  key: string; // "llm" | "search" | `mcp:${serverId}`
  token: string;
  expiresAt?: string | null;
  updatedAt: string;
}

export interface DevicePreferences {
  selectedModelId?: string;
  tokenPersistenceMode: TokenPersistenceMode;
  tokenTtlDays: number;
  lastBackupAt?: string | null;
  onboardingDismissed?: boolean;
}

export interface DeviceLocalStore {
  getClientId(): Promise<string>;
  getTabSessionId(): string;
  getPreferences(): Promise<DevicePreferences>;
  updatePreferences(patch: Partial<DevicePreferences>): Promise<DevicePreferences>;

  // Isolated Credential Store (never reachable by .zip export)
  getToken(key: string): Promise<string | null>;
  setToken(key: string, token: string, mode?: TokenPersistenceMode, ttlDays?: number): Promise<void>;
  deleteToken(key: string): Promise<void>;
  clearAllCredentials(): Promise<void>;
  subscribeCredentialChanges(listener: () => void): () => void;

  // Derived, rebuildable per-room BM25 cache
  getRoomSearchIndex(roomId: string): Promise<string | null>;
  setRoomSearchIndex(roomId: string, serializedJson: string): Promise<void>;
  deleteRoomSearchIndex(roomId: string): Promise<void>;
}

// ---------------------------------------------------------------------------
// Local Room BM25 Search & Media Pipeline
// ---------------------------------------------------------------------------

export interface LocalSearchHit {
  artifactId: string;
  artifactName: string;
  kind: ArtifactKind;
  score: number;
  excerpt: string;
  matchType: "bm25" | "exact";
  pageNumber?: number;
  lineStart?: number;
  lineEnd?: number;
  citationLabel: string; // e.g., "app.log L120-L165" or "spec.pdf (p. 14)"
}

export interface PdfIngestionProgress {
  stage: "reading" | "extracting" | "indexing" | "done";
  currentPage: number;
  totalPages: number;
}

export interface IngestFileOptions {
  roomId: string;
  file: File;
  onProgress?: (progress: PdfIngestionProgress) => void;
  signal?: AbortSignal;
}

// ---------------------------------------------------------------------------
// Unified .zip Export / Import
// ---------------------------------------------------------------------------

export interface ZipImportPreview {
  scope: "room" | "workspace" | "skill";
  schemaVersion: number;
  roomCount: number;
  roomNames: string[];
  chatCount: number;
  artifactCount: number;
  pinnedDocCount: number;
  skills: Array<{
    slug: string;
    name: string;
    description: string;
    fileCount?: number;
    bundledScripts?: Array<{ relativePath: string; executableInPyodide: boolean }>;
  }>;
  customMcpServers: Array<{ id: string; name: string; url: string }>;
  totalUncompressedBytes: number;
  warnings: string[];
}

export interface ZipImportOptions {
  enableImportedSkills: boolean;
  enableImportedMcpServers: boolean;
}

// ---------------------------------------------------------------------------
// Code Execution Seam (v1 PyodideIframeExecutor -> v1.5 K8sSandboxExecutor)
// ---------------------------------------------------------------------------

export interface ExecInputFile {
  name: string;
  data: ArrayBuffer;
}

export interface ExecOutputFile {
  name: string;
  mimeType: string;
  data: ArrayBuffer;
}

export interface ExecSkillScriptFile {
  slug: string;
  relativePath: string;
  data: ArrayBuffer;
}

export interface ExecRequest {
  chatId: string;
  code: string;
  language: "python" | "bash";
  inputFiles?: ExecInputFile[];
  skillScripts?: ExecSkillScriptFile[];
  timeoutMs?: number;
}

export interface ExecOutputChunk {
  stream: "stdout" | "stderr" | "status";
  text: string;
}

export interface ExecResult {
  exitCode: number;
  stdout: string;
  stderr: string;
  outputFiles: ExecOutputFile[];
  durationMs: number;
  timedOut?: boolean;
  cancelled?: boolean;
}

export interface ExecutionProvider {
  readonly id: "pyodide" | "k8s-sandbox";
  readonly supportedLanguages: ("python" | "bash")[];
  execute(
    req: ExecRequest,
    onOutput: (chunk: ExecOutputChunk) => void,
    signal?: AbortSignal
  ): Promise<ExecResult>;
  resetSession(chatId: string): Promise<void>;
}

// ---------------------------------------------------------------------------
// Shared Error Classes & Client/Search Interfaces (Decoupled Module Seam)
// ---------------------------------------------------------------------------

export class TokenExpiredError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(detail = "Your personal LLM API token was rejected (401/403). Update your token and retry.", status = 401) {
    super(detail);
    this.name = "TokenExpiredError";
    this.status = status;
    this.detail = detail;
  }
}

export class GatewayHttpError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly detail: string;
  readonly retryAfterSeconds?: number;
  readonly isContextLengthError?: boolean;

  constructor(
    status: number,
    detail: string,
    code?: string,
    opts?: { retryAfterSeconds?: number; isContextLengthError?: boolean }
  ) {
    super(detail);
    this.name = "GatewayHttpError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.retryAfterSeconds = opts?.retryAfterSeconds;
    this.isContextLengthError = opts?.isContextLengthError;
  }
}

export type McpTarget =
  | { kind: "catalog"; serverId: string }
  | { kind: "custom"; url: string; serverId: string };

export interface GatewayClientInterface {
  getCatalog(signal?: AbortSignal): Promise<GatewayCatalogResponse>;
  getCatalogSkillFile?(slug: string, relativePath: string, signal?: AbortSignal): Promise<{ text: string; contentType: string; bytes: Uint8Array }>;
  getSearchCapabilities(signal?: AbortSignal): Promise<SearchCapabilitiesResponse>;
  searchQuery(req: SearchQueryRequest, signal?: AbortSignal): Promise<SearchQueryResponse>;
  getDocumentContext(
    externalDocId: string,
    opts?: { chunkIndex?: number; window?: number; signal?: AbortSignal }
  ): Promise<DocumentContextResponse>;
  streamSearchAnswer(
    req: SearchAnswerRequest,
    handlers: {
      onDelta?: (text: string) => void;
      onCitations?: (citations: SearchAnswerCitation[]) => void;
      onDone?: (resp: SearchAnswerResponse) => void;
    },
    signal?: AbortSignal
  ): Promise<SearchAnswerResponse>;
  submitSearchFeedback(req: SearchFeedbackRequest, signal?: AbortSignal): Promise<void>;
  listLlmModels(overrideToken?: string, signal?: AbortSignal): Promise<Array<{ id: string; owned_by?: string }>>;
  streamChatCompletion(
    body: Record<string, unknown>,
    onEvent: (chunk: Record<string, unknown>) => void,
    signal?: AbortSignal
  ): Promise<void>;
  mcpRequest(
    target: McpTarget,
    init: {
      method: "POST" | "GET" | "DELETE";
      body?: string;
      sessionId?: string;
      protocolVersion?: string;
      accept?: string;
      signal?: AbortSignal;
    }
  ): Promise<Response>;
}

export interface RoomSearchManagerInterface {
  indexArtifact(roomId: string, artifact: Artifact, textOrPages: string | string[]): Promise<void>;
  removeArtifact(roomId: string, artifactId: string): Promise<void>;
  rebuildRoomIndex(roomId: string): Promise<void>;
  searchRoom(roomId: string, query: string, limit?: number): Promise<LocalSearchHit[]>;
  tokenizeCodeAndLog(text: string): string[];
}
