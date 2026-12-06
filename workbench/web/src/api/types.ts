// ---------------------------------------------------------------------------
// Auth & User Identity (TRD §4, §8.2)
// ---------------------------------------------------------------------------

export interface AuthFeatures {
  sandbox_enabled: boolean;
  tracehound_llm_enabled: boolean;
}

export interface AuthMeResponse {
  subject: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  groups: string[];
  csrf_token: string;
  auth_mode: "okta_bff" | "none" | string;
  features: AuthFeatures;
}

// ---------------------------------------------------------------------------
// Generic Pagination & Error Envelopes (TRD §8.1)
// ---------------------------------------------------------------------------

export interface PaginatedResponse<T> {
  items: T[];
  next_cursor: string | null;
}

export interface ApiErrorEnvelope {
  error?: {
    code?: string;
    message?: string;
    request_id?: string;
    details?: Record<string, unknown>;
  };
  detail?: unknown;
  message?: string;
}

// ---------------------------------------------------------------------------
// Tracehound Enterprise Search Proxy (TRD §3.1, §8.2)
// ---------------------------------------------------------------------------

export type ChunkType = "prose" | "log";
export type RecencyOption = "any" | "24h" | "7d" | "30d" | "90d";

export interface MetadataFilters {
  component: string;
  status: string;
  author: string;
}

export interface MatchedSnippet {
  chunk_index: number;
  total_chunks: number;
  chunk_type: ChunkType;
  text: string;
  score: number;
}

export interface SearchHitGroup {
  parent_doc_id: string;
  source_type: string;
  external_id: string;
  title: string;
  url: string;
  updated_at: string;
  score: number;
  metadata: Record<string, unknown>;
  snippets: MatchedSnippet[];
}

export interface SearchRequestPayload {
  query: string;
  source_types?: string[] | null;
  filters?: Record<string, string | string[]>;
  date_from?: string | null;
  date_to?: string | null;
  limit?: number;
  group_by_doc?: boolean;
  group_size?: number;
  use_reranker?: boolean;
}

export interface SearchResponse {
  query: string;
  took_ms: number;
  total_returned: number;
  results: SearchHitGroup[];
}

export interface SourceStatus {
  source_name: string;
  last_run_status: string;
  last_success_at: string | null;
  last_error: string | null;
  doc_count: number;
  chunk_count: number;
  dlq_count: number;
}

export interface SourcesResponse {
  active_collection: string;
  embedding_model: string;
  llm_enabled: boolean;
  reranker_enabled?: boolean;
  sources: SourceStatus[];
}

export interface DocumentChunk {
  chunk_index: number;
  total_chunks: number;
  chunk_type: ChunkType;
  text: string;
  title: string;
  source_type: string;
  url: string;
}

export interface DocumentContextResponse {
  parent_doc_id: string;
  chunks: DocumentChunk[];
}

export type FeedbackSignal = "thumbs_up" | "thumbs_down" | "click";

export interface FeedbackPayload {
  query: string;
  signal: FeedbackSignal;
  parent_doc_id?: string | null;
  comment?: string | null;
}

export interface AnswerRequestPayload {
  query: string;
  source_types?: string[] | null;
  filters?: Record<string, string | string[]>;
  date_from?: string | null;
  date_to?: string | null;
  limit?: number;
  stream: boolean;
}

export interface AnswerCitation {
  index: number;
  parent_doc_id: string;
  title: string;
  url: string;
  source_type: string;
  chunk_index: number;
}

export type AnswerStreamEvent =
  | { type: "citations"; model: string; citations: AnswerCitation[] }
  | { type: "delta"; text: string }
  | { type: "error"; message: string }
  | { type: "done" };

// ---------------------------------------------------------------------------
// Rooms, RBAC Members/Groups & Pinned Docs (TRD §4.6, §8.2, §9.1)
// ---------------------------------------------------------------------------

export type RoomRole = "owner" | "editor" | "viewer";
export type RoomVisibility = "private" | "org_wide";
export type RoomScope = "mine" | "shared" | "org_wide";

export interface RoomSummary {
  id: string;
  name: string;
  description: string;
  owner_subject: string;
  visibility: RoomVisibility;
  effective_role: RoomRole;
  storage_quota_bytes: number;
  storage_used_bytes: number;
  storage_reserved_bytes: number;
  archived_at: string | null;
  created_at: string;
  updated_at: string;
  member_count?: number;
  artifact_count?: number;
  chat_count?: number;
}

export interface RoomDetail extends RoomSummary {
  system_instructions: string;
  default_search_scope: Record<string, unknown>;
  enabled_skill_ids?: string[];
  enabled_mcp_server_ids?: string[];
}

export interface CreateRoomPayload {
  name: string;
  description?: string;
  system_instructions?: string;
  visibility?: RoomVisibility;
  default_search_scope?: Record<string, unknown>;
}

export interface UpdateRoomPayload {
  name?: string;
  description?: string;
  system_instructions?: string;
  visibility?: RoomVisibility;
  default_search_scope?: Record<string, unknown>;
  archived?: boolean;
}

export interface RoomMember {
  room_id: string;
  user_subject: string;
  email?: string;
  display_name?: string;
  role: RoomRole;
  added_by: string;
  created_at: string;
}

export interface RoomGroupGrant {
  room_id: string;
  okta_group: string;
  role: "editor" | "viewer";
  added_by: string;
  created_at: string;
}

export interface RoomMembersResponse {
  members: RoomMember[];
  group_grants: RoomGroupGrant[];
}

export interface PinnedDoc {
  id: string;
  room_id: string;
  parent_doc_id: string;
  title: string;
  source_type: string;
  url: string;
  note: string;
  pinned_by: string;
  pinned_at: string;
}

export interface CreatePinPayload {
  parent_doc_id: string;
  title: string;
  source_type: string;
  url: string;
  note?: string;
}

export interface RoomSearchHit {
  artifact_id: string;
  artifact_name: string;
  version: number;
  page_number: number | null;
  chunk_index: number;
  snippet: string;
  score: number;
}

export interface RoomSearchResponse {
  query: string;
  hits: RoomSearchHit[];
}

// ---------------------------------------------------------------------------
// Chats, Messages, HITL Approvals & Agent SSE Protocol (TRD §6.2, §6.3, §8.2)
// ---------------------------------------------------------------------------

export interface ChatSummary {
  id: string;
  room_id: string;
  title: string;
  created_by: string;
  active_turn_id: string | null;
  created_at: string;
  updated_at: string;
}

export type ChatDetail = ChatSummary;

export interface ChatCitation {
  index: number;
  source: "tracehound" | "room_artifact";
  title: string;
  parent_doc_id?: string | null;
  url?: string | null;
  artifact_id?: string | null;
  version?: number | null;
  page_number?: number | null;
  snippet?: string;
}

export interface ChatToolCallRecord {
  tool_call_id: string;
  source: "builtin" | "sandbox" | "mcp";
  server_name?: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  status?: "running" | "ok" | "error" | "denied" | "awaiting_approval";
  summary?: string;
  truncated?: boolean;
  sandbox_logs?: Array<{ stream: "stdout" | "stderr"; chunk: string }>;
}

export interface ChatMessage {
  id: string;
  chat_id: string;
  seq: number;
  role: "user" | "assistant" | "tool" | "system";
  content: string;
  status: "streaming" | "awaiting_approval" | "completed" | "cancelled" | "failed";
  model?: string | null;
  tool_calls: ChatToolCallRecord[];
  citations: ChatCitation[];
  attached_artifact_ids: string[];
  produced_artifact_ids: string[];
  created_by: string;
  created_at: string;
  thinking?: string;
}

export interface PendingToolApproval {
  id: string;
  approval_id?: string;
  chat_id: string;
  message_id: string;
  room_id: string;
  user_subject: string;
  tool_call_id: string;
  mcp_server_id: string;
  server_name?: string;
  tool_name: string;
  arguments_json: Record<string, unknown>;
  arguments_sha256: string;
  status: "pending" | "approved" | "denied" | "expired" | "executed";
  decided_at: string | null;
  expires_at: string;
  created_at: string;
}

export interface ChatMessagesResponse {
  items: ChatMessage[];
  next_cursor: string | null;
  pending_approvals: PendingToolApproval[];
}

export interface CreateTurnPayload {
  content: string;
  attached_artifact_ids?: string[];
  model_override?: string;
  enable_sandbox?: boolean;
}

export interface ApprovalDecisionPayload {
  decision: "approve" | "deny";
  arguments_sha256: string;
}

export type AgentSSEEvent =
  | {
      event: "turn_started";
      id?: string;
      data: {
        turn_id: string;
        message_id: string;
        chat_id: string;
        warnings?: string[];
      };
    }
  | {
      event: "thinking";
      id?: string;
      data: { delta: string };
    }
  | {
      event: "text_delta" | "token_delta";
      id?: string;
      data: { delta: string };
    }
  | {
      event: "tool_call";
      id?: string;
      data: {
        tool_call_id: string;
        source: "builtin" | "sandbox" | "mcp";
        server_name?: string;
        tool_name: string;
        arguments: Record<string, unknown>;
      };
    }
  | {
      event: "tool_result";
      id?: string;
      data: {
        tool_call_id: string;
        status: "ok" | "error" | "denied";
        summary: string;
        truncated: boolean;
      };
    }
  | {
      event: "sandbox_output";
      id?: string;
      data: {
        tool_call_id: string;
        stream: "stdout" | "stderr";
        chunk: string;
      };
    }
  | {
      event: "approval_required";
      id?: string;
      data: {
        approval_id: string;
        tool_call_id: string;
        mcp_server_id: string;
        server_name: string;
        tool_name: string;
        arguments: Record<string, unknown>;
        arguments_sha256: string;
        expires_at: string;
      };
    }
  | {
      event: "citation";
      id?: string;
      data: ChatCitation;
    }
  | {
      event: "artifact_created" | "artifact_updated";
      id?: string;
      data: {
        artifact_id: string;
        name: string;
        kind: ArtifactKind;
        version: number;
      };
    }
  | {
      event: "turn_completed";
      id?: string;
      data: {
        turn_id: string;
        message_id: string;
        status: "completed" | "cancelled" | "awaiting_approval";
        usage?: { prompt_tokens: number; completion_tokens: number };
      };
    }
  | {
      event: "error";
      id?: string;
      data: {
        code: string;
        message: string;
        retryable?: boolean;
      };
    };

// ---------------------------------------------------------------------------
// Room Artifacts & Two-Step Presigned Uploads (TRD §5.2, §5.3, §8.2)
// ---------------------------------------------------------------------------

export type ArtifactKind =
  | "text"
  | "markdown"
  | "code"
  | "json"
  | "csv"
  | "log"
  | "html"
  | "svg"
  | "pdf"
  | "image";

export type ArtifactProcessingStatus = "queued" | "processing" | "ready" | "failed" | "skipped";

export interface ArtifactSummary {
  id: string;
  room_id: string;
  name: string;
  mime_type: string;
  kind: ArtifactKind;
  current_version: number;
  size_bytes: number;
  processing_status?: ArtifactProcessingStatus;
  page_count?: number | null;
  extraction_truncated?: boolean;
  has_thumb?: boolean;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export type ArtifactDetail = ArtifactSummary;

export interface ArtifactVersion {
  id: string;
  artifact_id: string;
  room_id: string;
  version: number;
  size_bytes: number;
  expected_mime_type?: string;
  content_sha256?: string | null;
  page_count?: number | null;
  extraction_truncated?: boolean;
  upload_status: "pending" | "completing" | "uploaded" | "failed" | "expired";
  processing_status: ArtifactProcessingStatus;
  change_summary: string;
  created_by: string;
  created_at: string;
}

export interface InlineArtifactCreatePayload {
  name: string;
  kind: ArtifactKind;
  mime_type: string;
  content: string;
  change_summary?: string;
  artifact_id?: string;
}

export interface InitArtifactUploadPayload {
  name: string;
  kind: ArtifactKind;
  mime_type: string;
  declared_size_bytes: number;
  content_sha256?: string;
  artifact_id?: string;
  change_summary?: string;
}

export interface InitArtifactUploadResponse {
  upload_id: string;
  artifact_id: string;
  version: number;
  put_url: string;
  required_headers: Record<string, string>;
  expires_at: string;
}

export interface ArtifactPreviewResponse {
  artifact_id: string;
  version: number;
  kind: ArtifactKind;
  mime_type: string;
  content_text: string;
  truncated: boolean;
}

export interface ArtifactPresignViewResponse {
  url: string;
  expires_at: string;
}

// ---------------------------------------------------------------------------
// Skills (SKILL.md) (TRD §6.4, §8.2)
// ---------------------------------------------------------------------------

export type SkillVisibility = "private" | "group" | "org_wide";

export interface SkillSummary {
  id: string;
  slug: string;
  name: string;
  description: string;
  tags: string[];
  allowed_tools: string[];
  owner_subject: string;
  visibility: SkillVisibility;
  is_org_curated: boolean;
  current_version: number;
  group_grants?: string[];
  created_at: string;
  updated_at: string;
}

export interface SkillVersion {
  id: string;
  skill_id: string;
  version: number;
  raw_skill_markdown: string;
  description: string;
  body_markdown: string;
  change_summary: string;
  created_by: string;
  created_at: string;
}

export interface SkillDetail extends SkillSummary {
  body_markdown: string;
  raw_skill_markdown?: string;
  versions?: SkillVersion[];
}

export interface CreateSkillPayload {
  skill_markdown: string;
  visibility?: SkillVisibility;
  group_grants?: string[];
}

export interface UpdateSkillPayload {
  skill_markdown: string;
  visibility?: SkillVisibility;
  group_grants?: string[];
  change_summary?: string;
}

// ---------------------------------------------------------------------------
// Internal MCP Servers & Per-User Secrets (TRD §6.5, §8.2)
// ---------------------------------------------------------------------------

export type McpTransport = "streamable_http" | "sse";
export type McpAuthMode = "okta_passthrough" | "user_secret" | "none";

export interface McpToolPolicy {
  auto_approve_tools: string[];
  trust_readonly_hint: boolean;
}

export interface McpServer {
  id: string;
  slug?: string | null;
  name: string;
  url: string;
  transport: McpTransport;
  auth_mode: McpAuthMode;
  visibility: "private" | "org_wide";
  owner_subject: string;
  is_org_catalog: boolean;
  is_builtin_tracehound: boolean;
  tool_policy: McpToolPolicy;
  has_user_credential?: boolean;
  created_at: string;
  updated_at: string;
}

export interface CreateMcpServerPayload {
  name: string;
  url: string;
  transport: McpTransport;
  auth_mode: "user_secret" | "none";
  visibility: "private" | "org_wide";
}

export interface UpdateMcpServerPayload {
  name?: string;
  url?: string;
  transport?: McpTransport;
  auth_mode?: McpAuthMode;
  visibility?: "private" | "org_wide";
  tool_policy?: McpToolPolicy;
}

export interface McpToolSpec {
  name: string;
  description?: string;
  input_schema?: Record<string, unknown>;
  read_only_hint?: boolean;
}

export interface McpTestResponse {
  ok: boolean;
  tools: McpToolSpec[];
  error?: string | null;
}

// ---------------------------------------------------------------------------
// Admin: Org MCP Catalog, Audit Logs, Active Sandboxes (TRD §8.2)
// ---------------------------------------------------------------------------

export interface AdminMcpCatalogPayload {
  id?: string;
  slug?: string;
  name: string;
  url: string;
  transport: McpTransport;
  auth_mode: McpAuthMode;
  tool_policy: McpToolPolicy;
}

export interface AuditLogEntry {
  id: number;
  actor_subject: string;
  action: string;
  resource_type: string;
  resource_id: string;
  metadata: Record<string, unknown>;
  request_id: string | null;
  created_at: string;
}

export interface SandboxSessionRecord {
  id: string;
  room_id: string;
  chat_id: string;
  user_subject: string;
  backend: "k8s_agent_sandbox" | "k8s_pod" | "docker" | string;
  pod_or_container_id: string;
  status: "claiming" | "active" | "terminating" | "terminated" | string;
  last_active_at: string;
  idle_expires_at: string;
  max_expires_at: string;
  created_at: string;
}

export interface AdminSandboxPoolStats {
  backend?: string;
  enabled?: boolean;
  active_count?: number;
  max_per_user?: number;
  max_global?: number;
  warm_ready?: number;
}

export interface AdminSandboxesResponse {
  items: SandboxSessionRecord[];
  pool_stats?: AdminSandboxPoolStats;
  stats?: AdminSandboxPoolStats;
}
