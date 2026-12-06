import type {
  AdminMcpCatalogPayload,
  AdminSandboxesResponse,
  AgentSSEEvent,
  AnswerRequestPayload,
  AnswerStreamEvent,
  ApiErrorEnvelope,
  ApprovalDecisionPayload,
  ArtifactDetail,
  ArtifactPresignViewResponse,
  ArtifactPreviewResponse,
  ArtifactSummary,
  ArtifactVersion,
  AuditLogEntry,
  AuthMeResponse,
  ChatDetail,
  ChatMessagesResponse,
  ChatSummary,
  CreateMcpServerPayload,
  CreatePinPayload,
  CreateRoomPayload,
  CreateSkillPayload,
  CreateTurnPayload,
  DocumentContextResponse,
  FeedbackPayload,
  InitArtifactUploadPayload,
  InitArtifactUploadResponse,
  InlineArtifactCreatePayload,
  McpServer,
  McpTestResponse,
  PaginatedResponse,
  PinnedDoc,
  RoomDetail,
  RoomGroupGrant,
  RoomMember,
  RoomMembersResponse,
  RoomRole,
  RoomScope,
  RoomSearchResponse,
  RoomSummary,
  SearchRequestPayload,
  SearchResponse,
  SkillDetail,
  SkillSummary,
  SourcesResponse,
  UpdateMcpServerPayload,
  UpdateRoomPayload,
  UpdateSkillPayload,
} from "./types";

const STATE_CHANGING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

let cachedCsrfToken: string | null = null;
let redirectOnUnauthorized = true;

export function setRedirectOnUnauthorized(enabled: boolean): void {
  redirectOnUnauthorized = enabled;
}

export function setCachedCsrfToken(token: string | null): void {
  cachedCsrfToken = token && token.trim() ? token.trim() : null;
}

export function readCookie(name: string, cookieSource?: string): string | null {
  const source =
    cookieSource !== undefined
      ? cookieSource
      : typeof document !== "undefined"
      ? document.cookie
      : "";
  if (!source) return null;
  const prefix = `${name}=`;
  for (const part of source.split(";")) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return null;
}

export function getCsrfToken(): string | null {
  if (cachedCsrfToken) return cachedCsrfToken;
  const fromCookie = readCookie("wb_csrf");
  if (fromCookie) {
    cachedCsrfToken = fromCookie;
    return fromCookie;
  }
  return null;
}

const SAFE_RETURN_TO_RE = /^\/(?![/\\])[^\r\n]*$/;

export function buildLoginRedirectUrl(currentPath?: string): string {
  const path =
    currentPath ??
    (typeof window !== "undefined"
      ? `${window.location.pathname}${window.location.search}${window.location.hash}`
      : "/");
  const safePath = SAFE_RETURN_TO_RE.test(path) ? path : "/";
  return `/v1/auth/login?return_to=${encodeURIComponent(safePath)}`;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId?: string;
  readonly details?: Record<string, unknown>;

  constructor(
    status: number,
    message: string,
    code = "API_ERROR",
    requestId?: string,
    details?: Record<string, unknown>
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
    this.details = details;
  }
}

async function parseErrorResponse(res: Response): Promise<ApiError> {
  const fallback = res.statusText ? `${res.status} ${res.statusText}` : `Request failed (${res.status})`;
  try {
    const contentType = res.headers.get("content-type") ?? "";
    if (contentType.includes("application/json")) {
      const payload = (await res.json()) as ApiErrorEnvelope;
      if (payload?.error?.message) {
        return new ApiError(
          res.status,
          payload.error.message,
          payload.error.code ?? "API_ERROR",
          payload.error.request_id,
          payload.error.details
        );
      }
      if (typeof payload?.detail === "string" && payload.detail.trim()) {
        return new ApiError(res.status, payload.detail);
      }
      if (payload?.detail && typeof payload.detail === "object") {
        return new ApiError(res.status, JSON.stringify(payload.detail));
      }
      if (typeof payload?.message === "string" && payload.message.trim()) {
        return new ApiError(res.status, payload.message);
      }
    } else {
      const text = await res.text();
      if (text.trim()) {
        return new ApiError(res.status, text.trim().slice(0, 300));
      }
    }
  } catch {
    // Ignore parse errors
  }
  return new ApiError(res.status, fallback);
}

function handleUnauthorized(status: number, skipAuthRedirect?: boolean): void {
  if (
    status === 401 &&
    redirectOnUnauthorized &&
    !skipAuthRedirect &&
    typeof window !== "undefined"
  ) {
    const target = buildLoginRedirectUrl();
    window.location.assign(target);
  }
}

export interface RequestOptions {
  skipAuthRedirect?: boolean;
}

export function buildApiHeaders(method: string, extra?: HeadersInit, hasBody?: boolean): Headers {
  const headers = new Headers(extra);
  const upperMethod = method.toUpperCase();
  if (hasBody && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (STATE_CHANGING_METHODS.has(upperMethod)) {
    const csrf = getCsrfToken();
    if (csrf && !headers.has("X-CSRF-Token")) {
      headers.set("X-CSRF-Token", csrf);
    }
  }
  return headers;
}

export async function apiRequest<T>(
  path: string,
  init: RequestInit = {},
  options: RequestOptions = {}
): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const headers = buildApiHeaders(method, init.headers, Boolean(init.body));

  const res = await fetch(path, {
    ...init,
    method,
    credentials: "include",
    headers,
  });

  if (!res.ok) {
    const err = await parseErrorResponse(res);
    handleUnauthorized(res.status, options.skipAuthRedirect);
    throw err;
  }

  if (res.status === 204 || res.status === 202 && res.headers.get("content-length") === "0") {
    return undefined as T;
  }

  const contentType = res.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    return (await res.json()) as T;
  }

  return undefined as T;
}

function encodeDocumentPath(parentDocId: string): string {
  return parentDocId
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

// ---------------------------------------------------------------------------
// SSE Wire Protocol Parser (TRD §6.3)
// ---------------------------------------------------------------------------

export interface RawSseFrame {
  event?: string;
  id?: string;
  data: string;
}

/**
 * Parses an SSE byte stream into structured frames separated by blank lines.
 * Supports multi-line `data:` payloads, `event:` headers, `id:` headers,
 * and `: keepalive` comment frames.
 */
export async function consumeSseResponse(
  res: Response,
  onFrame: (frame: RawSseFrame) => void
): Promise<void> {
  if (!res.body) {
    throw new Error("Streaming response body is unavailable.");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let currentEvent: string | undefined;
  let currentId: string | undefined;
  let dataLines: string[] = [];

  const flushFrame = () => {
    if (dataLines.length === 0) {
      currentEvent = undefined;
      currentId = undefined;
      return;
    }
    const data = dataLines.join("\n");
    onFrame({
      event: currentEvent,
      id: currentId,
      data,
    });
    currentEvent = undefined;
    currentId = undefined;
    dataLines = [];
  };

  const processLine = (rawLine: string) => {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line === "") {
      flushFrame();
      return;
    }
    if (line.startsWith(":")) {
      // Heartbeat / keepalive comment
      return;
    }
    const colonIdx = line.indexOf(":");
    const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
    let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    if (field === "event") {
      currentEvent = value;
    } else if (field === "id") {
      currentId = value;
    } else if (field === "data") {
      dataLines.push(value);
    }
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        processLine(line);
      }
    }

    buffer += decoder.decode();
    if (buffer.length > 0) {
      for (const line of buffer.split("\n")) {
        processLine(line);
      }
    }
    flushFrame();
  } finally {
    reader.releaseLock();
  }
}

export function parseAgentSseFrame(frame: RawSseFrame): AgentSSEEvent | null {
  const trimmed = frame.data.trim();
  if (!trimmed || trimmed === "[DONE]") return null;

  try {
    const parsed = JSON.parse(trimmed) as Record<string, unknown>;
    const eventType =
      frame.event ||
      (typeof parsed.event === "string"
        ? parsed.event
        : typeof parsed.type === "string"
        ? parsed.type
        : "");

    if (!eventType) return null;

    // If backend wraps payload under `.data`, unwrap cleanly; otherwise use parsed object
    const payload =
      parsed.data && typeof parsed.data === "object" && !Array.isArray(parsed.data) && !frame.event
        ? (parsed.data as Record<string, unknown>)
        : parsed;

    return {
      event: eventType,
      id: frame.id,
      data: payload,
    } as AgentSSEEvent;
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------
// 1. Auth Endpoints
// ---------------------------------------------------------------------------

export async function fetchAuthMe(options?: RequestOptions): Promise<AuthMeResponse> {
  const me = await apiRequest<AuthMeResponse>("/v1/auth/me", {}, options);
  if (me?.csrf_token) {
    setCachedCsrfToken(me.csrf_token);
  }
  return me;
}

export async function logoutSession(): Promise<void> {
  await apiRequest<void>("/v1/auth/logout", { method: "POST" });
  setCachedCsrfToken(null);
}

export async function logoutAllSessions(): Promise<void> {
  await apiRequest<void>("/v1/auth/logout-all", { method: "POST" });
  setCachedCsrfToken(null);
}

// ---------------------------------------------------------------------------
// 2. Tracehound Enterprise Search Proxy
// ---------------------------------------------------------------------------

export function fetchSources(): Promise<SourcesResponse> {
  return apiRequest<SourcesResponse>("/v1/sources");
}

export function searchKnowledge(
  payload: SearchRequestPayload,
  signal?: AbortSignal
): Promise<SearchResponse> {
  return apiRequest<SearchResponse>("/v1/search", {
    method: "POST",
    body: JSON.stringify(payload),
    signal,
  });
}

export function fetchDocumentContext(
  parentDocId: string,
  chunkIndex?: number | null,
  windowSize = 3,
  signal?: AbortSignal
): Promise<DocumentContextResponse> {
  const params = new URLSearchParams();
  if (typeof chunkIndex === "number" && Number.isFinite(chunkIndex) && chunkIndex >= 0) {
    params.set("chunk_index", String(chunkIndex));
  }
  params.set("window", String(windowSize));
  return apiRequest<DocumentContextResponse>(
    `/v1/documents/${encodeDocumentPath(parentDocId)}?${params.toString()}`,
    { signal }
  );
}

export function submitSearchFeedback(payload: FeedbackPayload): Promise<void> {
  return apiRequest<void>("/v1/feedback", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function streamSearchAnswer(
  payload: AnswerRequestPayload,
  onEvent: (event: AnswerStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const headers = buildApiHeaders(
    "POST",
    { Accept: "text/event-stream", "Content-Type": "application/json" },
    true
  );

  const res = await fetch("/v1/answer", {
    method: "POST",
    credentials: "include",
    headers,
    body: JSON.stringify({ ...payload, stream: true }),
    signal,
  });

  if (!res.ok) {
    const err = await parseErrorResponse(res);
    handleUnauthorized(res.status);
    throw err;
  }

  let sawDone = false;
  await consumeSseResponse(res, (frame) => {
    const text = frame.data.trim();
    if (!text || text === "[DONE]") {
      if (!sawDone) {
        sawDone = true;
        onEvent({ type: "done" });
      }
      return;
    }
    try {
      const parsed = JSON.parse(text) as AnswerStreamEvent;
      if (parsed && typeof parsed === "object" && "type" in parsed) {
        if (parsed.type === "done") sawDone = true;
        onEvent(parsed);
      }
    } catch {
      // Ignore malformed lines
    }
  });

  if (!sawDone) {
    onEvent({ type: "done" });
  }
}

// ---------------------------------------------------------------------------
// 3. Rooms, Members, Okta Groups, Pins & Room Search
// ---------------------------------------------------------------------------

export function listRooms(params?: {
  scope?: RoomScope;
  q?: string;
  archived?: boolean;
  cursor?: string;
  limit?: number;
}): Promise<PaginatedResponse<RoomSummary>> {
  const sp = new URLSearchParams();
  if (params?.scope) sp.set("scope", params.scope);
  if (params?.q) sp.set("q", params.q);
  if (params?.archived !== undefined) sp.set("archived", String(params.archived));
  if (params?.cursor) sp.set("cursor", params.cursor);
  if (params?.limit) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiRequest<PaginatedResponse<RoomSummary>>(`/v1/rooms${qs ? `?${qs}` : ""}`);
}

export function createRoom(payload: CreateRoomPayload): Promise<RoomDetail> {
  return apiRequest<RoomDetail>("/v1/rooms", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function getRoom(roomId: string): Promise<RoomDetail> {
  return apiRequest<RoomDetail>(`/v1/rooms/${encodeURIComponent(roomId)}`);
}

export function updateRoom(roomId: string, payload: UpdateRoomPayload): Promise<RoomDetail> {
  return apiRequest<RoomDetail>(`/v1/rooms/${encodeURIComponent(roomId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export function deleteRoom(roomId: string): Promise<void> {
  return apiRequest<void>(`/v1/rooms/${encodeURIComponent(roomId)}`, {
    method: "DELETE",
  });
}

export function getRoomMembers(roomId: string): Promise<RoomMembersResponse> {
  return apiRequest<RoomMembersResponse>(`/v1/rooms/${encodeURIComponent(roomId)}/members`);
}

export function addRoomMember(
  roomId: string,
  payload: { email_or_subject: string; role: RoomRole }
): Promise<RoomMember> {
  return apiRequest<RoomMember>(`/v1/rooms/${encodeURIComponent(roomId)}/members`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function updateRoomMemberRole(
  roomId: string,
  subject: string,
  role: RoomRole
): Promise<RoomMember> {
  return apiRequest<RoomMember>(
    `/v1/rooms/${encodeURIComponent(roomId)}/members/${encodeURIComponent(subject)}`,
    {
      method: "PATCH",
      body: JSON.stringify({ role }),
    }
  );
}

export function removeRoomMember(roomId: string, subject: string): Promise<void> {
  return apiRequest<void>(
    `/v1/rooms/${encodeURIComponent(roomId)}/members/${encodeURIComponent(subject)}`,
    { method: "DELETE" }
  );
}

export function addRoomGroupGrant(
  roomId: string,
  payload: { okta_group: string; role: "editor" | "viewer" }
): Promise<RoomGroupGrant> {
  return apiRequest<RoomGroupGrant>(`/v1/rooms/${encodeURIComponent(roomId)}/groups`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function removeRoomGroupGrant(roomId: string, oktaGroup: string): Promise<void> {
  return apiRequest<void>(
    `/v1/rooms/${encodeURIComponent(roomId)}/groups/${encodeURIComponent(oktaGroup)}`,
    { method: "DELETE" }
  );
}

export function listRoomPins(roomId: string): Promise<{ items: PinnedDoc[] }> {
  return apiRequest<{ items: PinnedDoc[] }>(`/v1/rooms/${encodeURIComponent(roomId)}/pins`);
}

export function pinDocToRoom(roomId: string, payload: CreatePinPayload): Promise<PinnedDoc> {
  return apiRequest<PinnedDoc>(`/v1/rooms/${encodeURIComponent(roomId)}/pins`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function unpinDocFromRoom(roomId: string, pinId: string): Promise<void> {
  return apiRequest<void>(
    `/v1/rooms/${encodeURIComponent(roomId)}/pins/${encodeURIComponent(pinId)}`,
    { method: "DELETE" }
  );
}

export function searchRoomArtifacts(
  roomId: string,
  payload: { query: string; artifact_ids?: string[]; limit?: number }
): Promise<RoomSearchResponse> {
  return apiRequest<RoomSearchResponse>(`/v1/rooms/${encodeURIComponent(roomId)}/search`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

// ---------------------------------------------------------------------------
// 4. Chats, Messages, Agent SSE Turns & HITL Approvals
// ---------------------------------------------------------------------------

export function listRoomChats(
  roomId: string,
  cursor?: string,
  limit = 50
): Promise<PaginatedResponse<ChatSummary>> {
  const sp = new URLSearchParams({ limit: String(limit) });
  if (cursor) sp.set("cursor", cursor);
  return apiRequest<PaginatedResponse<ChatSummary>>(
    `/v1/rooms/${encodeURIComponent(roomId)}/chats?${sp.toString()}`
  );
}

export function createRoomChat(roomId: string, title?: string): Promise<ChatDetail> {
  return apiRequest<ChatDetail>(`/v1/rooms/${encodeURIComponent(roomId)}/chats`, {
    method: "POST",
    body: JSON.stringify(title ? { title } : {}),
  });
}

export function renameChat(chatId: string, title: string): Promise<ChatDetail> {
  return apiRequest<ChatDetail>(`/v1/chats/${encodeURIComponent(chatId)}`, {
    method: "PATCH",
    body: JSON.stringify({ title }),
  });
}

export function deleteChat(chatId: string): Promise<void> {
  return apiRequest<void>(`/v1/chats/${encodeURIComponent(chatId)}`, {
    method: "DELETE",
  });
}

export function listChatMessages(
  chatId: string,
  cursor?: string,
  limit = 100
): Promise<ChatMessagesResponse> {
  const sp = new URLSearchParams({ limit: String(limit) });
  if (cursor) sp.set("cursor", cursor);
  return apiRequest<ChatMessagesResponse>(
    `/v1/chats/${encodeURIComponent(chatId)}/messages?${sp.toString()}`
  );
}

export async function streamChatTurn(
  chatId: string,
  payload: CreateTurnPayload,
  onEvent: (event: AgentSSEEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const headers = buildApiHeaders(
    "POST",
    { Accept: "text/event-stream", "Content-Type": "application/json" },
    true
  );

  const res = await fetch(`/v1/chats/${encodeURIComponent(chatId)}/turns`, {
    method: "POST",
    credentials: "include",
    headers,
    body: JSON.stringify(payload),
    signal,
  });

  if (!res.ok) {
    const err = await parseErrorResponse(res);
    handleUnauthorized(res.status);
    throw err;
  }

  await consumeSseResponse(res, (frame) => {
    const parsed = parseAgentSseFrame(frame);
    if (parsed) onEvent(parsed);
  });
}

export async function streamApprovalDecision(
  chatId: string,
  approvalId: string,
  payload: ApprovalDecisionPayload,
  onEvent: (event: AgentSSEEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const headers = buildApiHeaders(
    "POST",
    { Accept: "text/event-stream", "Content-Type": "application/json" },
    true
  );

  const res = await fetch(
    `/v1/chats/${encodeURIComponent(chatId)}/approvals/${encodeURIComponent(approvalId)}`,
    {
      method: "POST",
      credentials: "include",
      headers,
      body: JSON.stringify(payload),
      signal,
    }
  );

  if (!res.ok) {
    const err = await parseErrorResponse(res);
    handleUnauthorized(res.status);
    throw err;
  }

  await consumeSseResponse(res, (frame) => {
    const parsed = parseAgentSseFrame(frame);
    if (parsed) onEvent(parsed);
  });
}

export function cancelChatTurn(chatId: string): Promise<{ cancelled: boolean }> {
  return apiRequest<{ cancelled: boolean }>(
    `/v1/chats/${encodeURIComponent(chatId)}/cancel`,
    { method: "POST" }
  );
}

// ---------------------------------------------------------------------------
// 5. Artifacts & Two-Step Direct-to-S3 Presigned Uploads
// ---------------------------------------------------------------------------

export function listRoomArtifacts(
  roomId: string,
  params?: { kind?: string; q?: string; cursor?: string; limit?: number }
): Promise<PaginatedResponse<ArtifactSummary>> {
  const sp = new URLSearchParams();
  if (params?.kind) sp.set("kind", params.kind);
  if (params?.q) sp.set("q", params.q);
  if (params?.cursor) sp.set("cursor", params.cursor);
  if (params?.limit) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiRequest<PaginatedResponse<ArtifactSummary>>(
    `/v1/rooms/${encodeURIComponent(roomId)}/artifacts${qs ? `?${qs}` : ""}`
  );
}

export function createInlineArtifact(
  roomId: string,
  payload: InlineArtifactCreatePayload
): Promise<ArtifactDetail> {
  return apiRequest<ArtifactDetail>(`/v1/rooms/${encodeURIComponent(roomId)}/artifacts`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function initArtifactUpload(
  roomId: string,
  payload: InitArtifactUploadPayload
): Promise<InitArtifactUploadResponse> {
  return apiRequest<InitArtifactUploadResponse>(
    `/v1/rooms/${encodeURIComponent(roomId)}/artifacts/uploads/init`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    }
  );
}

export function completeArtifactUpload(
  roomId: string,
  uploadId: string,
  etag?: string
): Promise<ArtifactDetail> {
  return apiRequest<ArtifactDetail>(
    `/v1/rooms/${encodeURIComponent(roomId)}/artifacts/uploads/${encodeURIComponent(uploadId)}/complete`,
    {
      method: "POST",
      body: JSON.stringify(etag ? { etag } : {}),
    }
  );
}

/**
 * Full two-step direct-to-S3 upload helper (TRD §5.2):
 *   1. POST /uploads/init (reserves room quota + signs presigned PUT)
 *   2. Direct PUT to Nutanix S3 / MinIO with required_headers only (no credentials/CSRF)
 *   3. POST /uploads/{upload_id}/complete (HeadObject + magic bytes + CopyObject + worker enqueue)
 */
export async function uploadArtifactDirectToS3(
  roomId: string,
  file: File,
  metadata: {
    kind: InitArtifactUploadPayload["kind"];
    mime_type: string;
    artifact_id?: string;
    change_summary?: string;
  },
  onProgress?: (stage: "init" | "uploading" | "completing") => void
): Promise<ArtifactDetail> {
  onProgress?.("init");
  const initResp = await initArtifactUpload(roomId, {
    name: file.name,
    kind: metadata.kind,
    mime_type: metadata.mime_type,
    declared_size_bytes: file.size,
    artifact_id: metadata.artifact_id,
    change_summary: metadata.change_summary,
  });

  onProgress?.("uploading");
  const putHeaders = new Headers();
  for (const [k, v] of Object.entries(initResp.required_headers ?? {})) {
    // Browser forbids manually setting Content-Length on fetch; S3 derives it from Blob length
    if (k.toLowerCase() === "content-length") continue;
    putHeaders.set(k, v);
  }
  if (!putHeaders.has("Content-Type")) {
    putHeaders.set("Content-Type", metadata.mime_type);
  }

  const s3Res = await fetch(initResp.put_url, {
    method: "PUT",
    headers: putHeaders,
    body: file,
    credentials: "omit",
  });

  if (!s3Res.ok) {
    throw new ApiError(
      s3Res.status,
      `Direct object storage upload failed (${s3Res.status} ${s3Res.statusText})`,
      "S3_UPLOAD_FAILED"
    );
  }

  const etag = s3Res.headers.get("ETag") ?? s3Res.headers.get("etag") ?? undefined;
  onProgress?.("completing");
  return completeArtifactUpload(roomId, initResp.upload_id, etag);
}

export function getArtifact(artifactId: string): Promise<ArtifactDetail> {
  return apiRequest<ArtifactDetail>(`/v1/artifacts/${encodeURIComponent(artifactId)}`);
}

export function listArtifactVersions(
  artifactId: string
): Promise<{ versions: ArtifactVersion[] }> {
  return apiRequest<{ versions: ArtifactVersion[] }>(
    `/v1/artifacts/${encodeURIComponent(artifactId)}/versions`
  );
}

export function revertArtifactVersion(
  artifactId: string,
  targetVersion: number,
  changeSummary?: string
): Promise<ArtifactDetail> {
  return apiRequest<ArtifactDetail>(
    `/v1/artifacts/${encodeURIComponent(artifactId)}/revert`,
    {
      method: "POST",
      body: JSON.stringify({
        target_version: targetVersion,
        change_summary: changeSummary,
      }),
    }
  );
}

export function getArtifactPreview(
  artifactId: string,
  version?: number
): Promise<ArtifactPreviewResponse> {
  const qs = version !== undefined ? `?version=${version}` : "";
  return apiRequest<ArtifactPreviewResponse>(
    `/v1/artifacts/${encodeURIComponent(artifactId)}/preview${qs}`
  );
}

export function getArtifactPresignView(
  artifactId: string,
  variant: "raw" | "thumb" = "raw",
  version?: number
): Promise<ArtifactPresignViewResponse> {
  const sp = new URLSearchParams({ variant });
  if (version !== undefined) sp.set("version", String(version));
  return apiRequest<ArtifactPresignViewResponse>(
    `/v1/artifacts/${encodeURIComponent(artifactId)}/presign-view?${sp.toString()}`
  );
}

export function getArtifactDownloadUrl(artifactId: string, version?: number): string {
  const qs = version !== undefined ? `?version=${version}` : "";
  return `/v1/artifacts/${encodeURIComponent(artifactId)}/download${qs}`;
}

export function deleteArtifact(artifactId: string): Promise<void> {
  return apiRequest<void>(`/v1/artifacts/${encodeURIComponent(artifactId)}`, {
    method: "DELETE",
  });
}

// ---------------------------------------------------------------------------
// 6. Skills (SKILL.md) Registry
// ---------------------------------------------------------------------------

export function listSkills(params?: {
  scope?: RoomScope;
  q?: string;
}): Promise<PaginatedResponse<SkillSummary> | { items: SkillSummary[] }> {
  const sp = new URLSearchParams();
  if (params?.scope) sp.set("scope", params.scope);
  if (params?.q) sp.set("q", params.q);
  const qs = sp.toString();
  return apiRequest<PaginatedResponse<SkillSummary>>(`/v1/skills${qs ? `?${qs}` : ""}`);
}

export function createSkill(payload: CreateSkillPayload): Promise<SkillDetail> {
  return apiRequest<SkillDetail>("/v1/skills", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function getSkill(skillId: string): Promise<SkillDetail> {
  return apiRequest<SkillDetail>(`/v1/skills/${encodeURIComponent(skillId)}`);
}

export function updateSkill(skillId: string, payload: UpdateSkillPayload): Promise<SkillDetail> {
  return apiRequest<SkillDetail>(`/v1/skills/${encodeURIComponent(skillId)}`, {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export function deleteSkill(skillId: string): Promise<void> {
  return apiRequest<void>(`/v1/skills/${encodeURIComponent(skillId)}`, {
    method: "DELETE",
  });
}

export function setRoomSkills(roomId: string, skillIds: string[]): Promise<void> {
  return apiRequest<void>(`/v1/rooms/${encodeURIComponent(roomId)}/skills`, {
    method: "PUT",
    body: JSON.stringify({ skill_ids: skillIds }),
  });
}

// ---------------------------------------------------------------------------
// 7. MCP Servers, Per-User Secrets & Test Connection
// ---------------------------------------------------------------------------

export function listMcpServers(): Promise<{ items: McpServer[] }> {
  return apiRequest<{ items: McpServer[] }>("/v1/mcp-servers");
}

export function createMcpServer(payload: CreateMcpServerPayload): Promise<McpServer> {
  return apiRequest<McpServer>("/v1/mcp-servers", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function updateMcpServer(
  serverId: string,
  payload: UpdateMcpServerPayload
): Promise<McpServer> {
  return apiRequest<McpServer>(`/v1/mcp-servers/${encodeURIComponent(serverId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export function deleteMcpServer(serverId: string): Promise<void> {
  return apiRequest<void>(`/v1/mcp-servers/${encodeURIComponent(serverId)}`, {
    method: "DELETE",
  });
}

export function saveMcpUserSecret(serverId: string, secretValue: string): Promise<void> {
  return apiRequest<void>(`/v1/mcp-servers/${encodeURIComponent(serverId)}/credentials`, {
    method: "PUT",
    body: JSON.stringify({ secret_value: secretValue }),
  });
}

export function deleteMcpUserSecret(serverId: string): Promise<void> {
  return apiRequest<void>(`/v1/mcp-servers/${encodeURIComponent(serverId)}/credentials`, {
    method: "DELETE",
  });
}

export function testMcpServer(serverId: string): Promise<McpTestResponse> {
  return apiRequest<McpTestResponse>(`/v1/mcp-servers/${encodeURIComponent(serverId)}/test`, {
    method: "POST",
  });
}

export function setRoomMcpServers(roomId: string, mcpServerIds: string[]): Promise<void> {
  return apiRequest<void>(`/v1/rooms/${encodeURIComponent(roomId)}/mcp-servers`, {
    method: "PUT",
    body: JSON.stringify({ mcp_server_ids: mcpServerIds }),
  });
}

// ---------------------------------------------------------------------------
// 8. Admin Endpoints
// ---------------------------------------------------------------------------

export function upsertAdminMcpCatalog(payload: AdminMcpCatalogPayload): Promise<McpServer> {
  if (payload.id) {
    const { id, slug: _slug, ...patchBody } = payload;
    return apiRequest<McpServer>(`/v1/admin/mcp-catalog/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(patchBody),
    });
  }
  return apiRequest<McpServer>("/v1/admin/mcp-catalog", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function transferRoomOwner(
  roomId: string,
  payload: { new_owner_subject: string; reason: string }
): Promise<RoomDetail> {
  return apiRequest<RoomDetail>(
    `/v1/admin/rooms/${encodeURIComponent(roomId)}/transfer-owner`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    }
  );
}

export function listAuditLogs(params?: {
  cursor?: string;
  limit?: number;
  action?: string;
}): Promise<PaginatedResponse<AuditLogEntry>> {
  const sp = new URLSearchParams();
  if (params?.cursor) sp.set("cursor", params.cursor);
  if (params?.limit) sp.set("limit", String(params.limit));
  if (params?.action) sp.set("action", params.action);
  const qs = sp.toString();
  return apiRequest<PaginatedResponse<AuditLogEntry>>(
    `/v1/admin/audit-logs${qs ? `?${qs}` : ""}`
  );
}

export function listAdminSandboxes(): Promise<AdminSandboxesResponse> {
  return apiRequest<AdminSandboxesResponse>("/v1/admin/sandboxes");
}

export function terminateAdminSandbox(sandboxId: string): Promise<void> {
  return apiRequest<void>(
    `/v1/admin/sandboxes/${encodeURIComponent(sandboxId)}/terminate`,
    {
      method: "POST",
    }
  );
}
