import type {
  AnswerRequestPayload,
  AnswerStreamEvent,
  DLQResponse,
  DLQRetryRequest,
  DLQRetryResponse,
  DocumentContextResponse,
  FeedbackPayload,
  ModelsHealthResponse,
  SearchRequestPayload,
  SearchResponse,
  SourcesResponse,
  SyncTriggerResponse,
} from "./types";

export const AUTH_TOKEN_STORAGE_KEY = "tracehound_auth_token";

export class ApiError extends Error {
  readonly status: number;
  readonly isAuthError: boolean;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.isAuthError = status === 401 || status === 403;
  }
}

type AuthErrorListener = (error: ApiError) => void;
const authErrorListeners = new Set<AuthErrorListener>();

export function subscribeAuthError(listener: AuthErrorListener): () => void {
  authErrorListeners.add(listener);
  return () => {
    authErrorListeners.delete(listener);
  };
}

function notifyAuthError(error: ApiError): void {
  for (const listener of authErrorListeners) {
    listener(error);
  }
}

export function getAuthToken(): string {
  try {
    return window.sessionStorage.getItem(AUTH_TOKEN_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

export function setAuthToken(token: string): void {
  const cleaned = token.trim();
  try {
    if (cleaned) {
      window.sessionStorage.setItem(AUTH_TOKEN_STORAGE_KEY, cleaned);
    } else {
      window.sessionStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
    }
  } catch {
    // Ignore storage errors in restricted browsing modes
  }
}

export function clearAuthToken(): void {
  try {
    window.sessionStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
  } catch {
    // Ignore storage errors
  }
}

function buildHeaders(extra?: HeadersInit): Headers {
  const headers = new Headers(extra);
  const token = getAuthToken();
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  return headers;
}

async function parseErrorDetail(res: Response): Promise<string> {
  const fallback = `Request failed (${res.status})`;
  try {
    const contentType = res.headers.get("content-type") ?? "";
    if (contentType.includes("application/json")) {
      const data: unknown = await res.json();
      if (data && typeof data === "object" && "detail" in data) {
        const detail = (data as { detail: unknown }).detail;
        if (typeof detail === "string" && detail.trim()) return detail;
        if (detail && typeof detail === "object") return JSON.stringify(detail);
      }
      if (data && typeof data === "object" && "message" in data) {
        const msg = (data as { message: unknown }).message;
        if (typeof msg === "string" && msg.trim()) return msg;
      }
    } else {
      const text = await res.text();
      if (text.trim()) return text.trim().slice(0, 240);
    }
  } catch {
    // Fall back to HTTP status text
  }
  return res.statusText ? `${res.status} ${res.statusText}` : fallback;
}

async function apiRequest<T>(
  path: string,
  init: RequestInit = {},
  options: { notifyOnAuthError?: boolean } = {}
): Promise<T> {
  const { notifyOnAuthError = true } = options;
  const headers = buildHeaders(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const res = await fetch(path, {
    ...init,
    headers,
  });

  if (!res.ok) {
    const detail = await parseErrorDetail(res);
    const err = new ApiError(res.status, detail);
    if (err.isAuthError && notifyOnAuthError) {
      notifyAuthError(err);
    }
    throw err;
  }

  if (res.status === 204) {
    return undefined as T;
  }

  return (await res.json()) as T;
}

function encodeDocumentPath(parentDocId: string): string {
  return parentDocId
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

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

export function submitFeedback(payload: FeedbackPayload): Promise<{ status: string }> {
  return apiRequest<{ status: string }>(
    "/v1/feedback",
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
    { notifyOnAuthError: false }
  );
}

export function triggerSourceSync(
  source: string,
  fullBackfill = false
): Promise<SyncTriggerResponse> {
  return apiRequest<SyncTriggerResponse>(`/v1/admin/sync/${encodeURIComponent(source)}`, {
    method: "POST",
    body: JSON.stringify({ full_backfill: fullBackfill }),
  });
}

export function fetchDlq(source?: string | null, limit = 100, offset = 0): Promise<DLQResponse> {
  const params = new URLSearchParams();
  if (source) params.set("source", source);
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  return apiRequest<DLQResponse>(`/v1/admin/dlq?${params.toString()}`);
}

export function retryDlq(payload: DLQRetryRequest = {}): Promise<DLQRetryResponse> {
  return apiRequest<DLQRetryResponse>("/v1/admin/dlq/retry", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchModelsHealth(): Promise<ModelsHealthResponse> {
  return apiRequest<ModelsHealthResponse>("/v1/admin/models/health");
}

export interface StreamAnswerCallbacks {
  onEvent: (event: AnswerStreamEvent) => void;
}

export async function streamAnswer(
  payload: AnswerRequestPayload,
  callbacks: StreamAnswerCallbacks,
  signal?: AbortSignal
): Promise<void> {
  const headers = buildHeaders({
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  });

  const res = await fetch("/v1/answer", {
    method: "POST",
    headers,
    body: JSON.stringify({ ...payload, stream: true }),
    signal,
  });

  if (!res.ok) {
    const detail = await parseErrorDetail(res);
    const err = new ApiError(res.status, detail);
    if (err.isAuthError) {
      notifyAuthError(err);
    }
    throw err;
  }

  if (!res.body) {
    throw new Error("Streaming response body is unavailable in this browser.");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let receivedDone = false;

  const processLine = (rawLine: string) => {
    const line = rawLine.trim();
    if (!line || line.startsWith(":")) return;
    if (!line.startsWith("data:")) return;

    const jsonStr = line.slice(5).trim();
    if (!jsonStr || jsonStr === "[DONE]") {
      if (!receivedDone) {
        receivedDone = true;
        callbacks.onEvent({ type: "done" });
      }
      return;
    }

    try {
      const parsed = JSON.parse(jsonStr) as AnswerStreamEvent;
      if (parsed && typeof parsed === "object" && "type" in parsed) {
        if (parsed.type === "done") {
          receivedDone = true;
        }
        callbacks.onEvent(parsed);
      }
    } catch {
      // Skip malformed SSE keepalive/partial lines safely
    }
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        processLine(line);
      }
    }

    buffer += decoder.decode();
    if (buffer.trim()) {
      for (const line of buffer.split(/\r?\n/)) {
        processLine(line);
      }
    }

    if (!receivedDone) {
      callbacks.onEvent({ type: "done" });
    }
  } finally {
    reader.releaseLock();
  }
}
