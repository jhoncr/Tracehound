/**
 * Frontend Gateway HTTP & SSE Client (`GatewayClient`).
 *
 * Communicates strictly with same-origin `workbench-gateway` (`/gw/*`):
 *  - Always attaches `X-Workbench-Client-Id` (decoupled from personal tokens)
 *  - Forwards personal LLM token (`Authorization: Bearer ...`) on `/gw/llm/*`
 *  - Forwards optional search token (`X-Search-Authorization`) on `/gw/search/*`
 *  - Forwards optional per-MCP token (`X-MCP-Authorization`) on `/gw/mcp/*`
 *  - Throws `TokenExpiredError` on HTTP 401/403 from `/gw/llm/*`
 *  - Incrementally parses Server-Sent Events (SSE) for `/gw/llm/v1/chat/completions`
 *    and `/gw/search/answer`.
 */

import {
  GatewayHttpError,
  TokenExpiredError,
  type DeviceLocalStore,
  type DocumentContextResponse,
  type GatewayCatalogResponse,
  type GatewayClientInterface,
  type McpTarget,
  type SearchAnswerCitation,
  type SearchAnswerRequest,
  type SearchAnswerResponse,
  type SearchCapabilitiesResponse,
  type SearchFeedbackRequest,
  type SearchQueryRequest,
  type SearchQueryResponse,
} from "../types/contracts";

export { GatewayHttpError, TokenExpiredError };

interface SseEvent {
  event: string;
  data: string;
  id?: string;
}

function formatBearerToken(token: string): string {
  const trimmed = token.trim();
  if (/^bearer\s+/i.test(trimmed)) {
    return trimmed;
  }
  return `Bearer ${trimmed}`;
}

function encodeDocumentPath(externalDocId: string): string {
  const segments = externalDocId.split("/").filter((s) => s.length > 0);
  if (segments.length === 0) {
    throw new GatewayHttpError(400, "Invalid empty document ID.", "invalid_doc_id");
  }
  for (const seg of segments) {
    if (seg === "." || seg === ".." || seg.includes("\\") || seg.includes("\0")) {
      throw new GatewayHttpError(400, "Invalid document ID path segment.", "invalid_doc_id");
    }
  }
  return segments.map((s) => encodeURIComponent(s)).join("/");
}

const VALID_SKILL_SLUG_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const ALLOWED_SKILL_FILE_ROOTS = new Set(["references", "templates", "scripts"]);

function encodeCatalogSkillPath(
  slug: string,
  relativePath: string
): { encodedSlug: string; encodedPath: string } {
  const cleanSlug = typeof slug === "string" ? slug.trim() : "";
  if (!VALID_SKILL_SLUG_RE.test(cleanSlug)) {
    throw new GatewayHttpError(400, `Invalid skill slug '${String(slug)}'.`, "invalid_skill_path");
  }
  if (
    typeof relativePath !== "string" ||
    relativePath.length === 0 ||
    /[\x00-\x1f\x7f]/.test(relativePath) ||
    relativePath.includes("\\") ||
    relativePath.startsWith("/") ||
    relativePath.endsWith("/") ||
    /^[A-Za-z]:/.test(relativePath)
  ) {
    throw new GatewayHttpError(
      400,
      `Invalid skill relative path '${String(relativePath)}'.`,
      "invalid_skill_path"
    );
  }
  const segments = relativePath.split("/");
  for (const seg of segments) {
    if (!seg || seg.trim().length === 0 || seg === "." || seg === ".." || seg.startsWith(".")) {
      throw new GatewayHttpError(
        400,
        `Invalid skill relative path segment in '${relativePath}'.`,
        "invalid_skill_path"
      );
    }
  }
  const isSkillMd = segments.length === 1 && segments[0] === "SKILL.md";
  const isAllowedBundleFile = segments.length >= 2 && ALLOWED_SKILL_FILE_ROOTS.has(segments[0]);
  if (!isSkillMd && !isAllowedBundleFile) {
    throw new GatewayHttpError(
      400,
      `Skill file path '${relativePath}' must be 'SKILL.md' or under references/, templates/, or scripts/.`,
      "invalid_skill_path"
    );
  }
  return {
    encodedSlug: encodeURIComponent(cleanSlug),
    encodedPath: segments.map((s) => encodeURIComponent(s)).join("/"),
  };
}

const CONTEXT_LENGTH_PATTERNS: readonly RegExp[] = [
  /context_length_exceeded/i,
  /maximum context length/i,
  /too many tokens/i,
  /exceeds the maximum context/i,
  /prompt is too long/i,
  /exceeds?\s+(?:the\s+)?(?:model(?:'s)?\s+)?(?:max(?:imum)?\s+)?(?:context|token)\s*(?:length|window|limit)/i,
  /max_model_len/i,
  /input\s+(?:length|tokens?).*exceed/i,
];

function parseRetryAfterSeconds(headerValue: string | null): number | undefined {
  if (!headerValue) {
    return undefined;
  }
  const trimmed = headerValue.trim();
  if (!trimmed) {
    return undefined;
  }
  if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
    const parsed = Number(trimmed);
    if (Number.isFinite(parsed) && parsed >= 0) {
      return Math.ceil(parsed);
    }
    return undefined;
  }
  const dateMs = Date.parse(trimmed);
  if (!Number.isNaN(dateMs)) {
    const deltaSeconds = Math.ceil((dateMs - Date.now()) / 1000);
    return Math.max(0, deltaSeconds);
  }
  return undefined;
}

function isContextLengthOverflow(
  status: number,
  detail: string,
  code?: string,
  extraText?: string
): boolean {
  if (status !== 400) {
    return false;
  }
  const haystack = [code, detail, extraText].filter(Boolean).join(" ");
  return CONTEXT_LENGTH_PATTERNS.some((pattern) => pattern.test(haystack));
}

function parseSseBlock(block: string): SseEvent | null {
  const lines = block.split(/\r?\n/);
  let eventName = "message";
  let id: string | undefined;
  const dataLines: string[] = [];

  for (const rawLine of lines) {
    if (!rawLine || rawLine.startsWith(":")) {
      continue;
    }
    const colonIdx = rawLine.indexOf(":");
    const field = colonIdx === -1 ? rawLine : rawLine.slice(0, colonIdx);
    let value = colonIdx === -1 ? "" : rawLine.slice(colonIdx + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    switch (field) {
      case "event":
        eventName = value || "message";
        break;
      case "data":
        dataLines.push(value);
        break;
      case "id":
        id = value;
        break;
      default:
        break;
    }
  }

  if (dataLines.length === 0) {
    return null;
  }
  return {
    event: eventName,
    data: dataLines.join("\n"),
    id,
  };
}

async function consumeSseResponse(
  response: Response,
  onEvent: (event: SseEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  if (!response.body || typeof response.body.getReader !== "function") {
    const fullText = await response.text();
    const blocks = fullText.split(/\r?\n\r?\n/);
    for (const block of blocks) {
      if (signal?.aborted) {
        throw new DOMException("The operation was aborted.", "AbortError");
      }
      const parsed = parseSseBlock(block);
      if (parsed) {
        onEvent(parsed);
      }
    }
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  const flushCompleteBlocks = () => {
    // Support both \r\n\r\n and \n\n event boundaries.
    const normalized = buffer.replace(/\r\n/g, "\n");
    const parts = normalized.split("\n\n");
    buffer = parts.pop() ?? "";
    for (const block of parts) {
      const parsed = parseSseBlock(block);
      if (parsed) {
        onEvent(parsed);
      }
    }
  };

  try {
    while (true) {
      if (signal?.aborted) {
        throw new DOMException("The operation was aborted.", "AbortError");
      }
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      if (value) {
        buffer += decoder.decode(value, { stream: true });
        flushCompleteBlocks();
      }
    }

    buffer += decoder.decode();
    flushCompleteBlocks();

    const trailing = buffer.trim();
    if (trailing) {
      const parsed = parseSseBlock(trailing);
      if (parsed) {
        onEvent(parsed);
      }
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      // Ignore cancel errors on closed stream.
    }
    try {
      reader.releaseLock();
    } catch {
      // Ignore release errors.
    }
  }
}

export class GatewayClient implements GatewayClientInterface {
  private readonly deviceStore: DeviceLocalStore;
  private readonly baseUrl: string;

  constructor(deviceStore: DeviceLocalStore, baseUrl = "") {
    this.deviceStore = deviceStore;
    this.baseUrl = baseUrl.replace(/\/+$/, "");
  }

  private url(path: string): string {
    return `${this.baseUrl}${path}`;
  }

  private async baseHeaders(extra?: Record<string, string>): Promise<Record<string, string>> {
    const clientId = await this.deviceStore.getClientId();
    return {
      "X-Workbench-Client-Id": clientId,
      ...(extra ?? {}),
    };
  }

  private async searchHeaders(extra?: Record<string, string>): Promise<Record<string, string>> {
    const headers = await this.baseHeaders(extra);
    const searchToken = await this.deviceStore.getToken("search");
    if (searchToken) {
      headers["X-Search-Authorization"] = formatBearerToken(searchToken);
    }
    return headers;
  }

  private async llmHeaders(
    overrideToken?: string,
    extra?: Record<string, string>
  ): Promise<Record<string, string>> {
    const headers = await this.baseHeaders(extra);
    const token = overrideToken?.trim() || (await this.deviceStore.getToken("llm"));
    if (token) {
      headers["Authorization"] = formatBearerToken(token);
    }
    return headers;
  }

  private async throwResponseError(response: Response, isLlm: boolean): Promise<never> {
    let detail = response.statusText || `HTTP ${response.status}`;
    let code: string | undefined;
    let extraErrorText: string | undefined;

    try {
      const text = await response.text();
      if (text) {
        extraErrorText = text.slice(0, 600);
        try {
          const parsed = JSON.parse(text) as Record<string, unknown>;
          if (typeof parsed.detail === "string" && parsed.detail) {
            detail = parsed.detail;
          } else if (
            parsed.error &&
            typeof parsed.error === "object" &&
            typeof (parsed.error as Record<string, unknown>).message === "string"
          ) {
            const errObj = parsed.error as Record<string, unknown>;
            detail = String(errObj.message);
            if (typeof errObj.code === "string") {
              code = errObj.code;
            } else if (typeof errObj.type === "string") {
              code = errObj.type;
            }
          } else if (typeof parsed.message === "string" && parsed.message) {
            detail = parsed.message;
          } else {
            detail = text.slice(0, 400);
          }
          if (!code && typeof parsed.code === "string") {
            code = parsed.code;
          }
        } catch {
          detail = text.slice(0, 400);
        }
      }
    } catch {
      // Keep default statusText detail.
    }

    if (isLlm && (response.status === 401 || response.status === 403)) {
      throw new TokenExpiredError(detail, response.status);
    }

    const retryAfterHeader =
      response.headers && typeof response.headers.get === "function"
        ? response.headers.get("retry-after")
        : null;
    const retryAfterSeconds = parseRetryAfterSeconds(retryAfterHeader);
    const isContextLengthError = isContextLengthOverflow(
      response.status,
      detail,
      code,
      extraErrorText
    );

    const errOpts: { retryAfterSeconds?: number; isContextLengthError?: boolean } = {};
    if (retryAfterSeconds !== undefined) {
      errOpts.retryAfterSeconds = retryAfterSeconds;
    }
    if (isContextLengthError) {
      errOpts.isContextLengthError = true;
    }

    throw new GatewayHttpError(
      response.status,
      detail,
      code,
      Object.keys(errOpts).length > 0 ? errOpts : undefined
    );
  }

  // -------------------------------------------------------------------------
  // Catalog & Enterprise Search (/gw/catalog, /gw/search/*)
  // -------------------------------------------------------------------------

  async getCatalog(signal?: AbortSignal): Promise<GatewayCatalogResponse> {
    const headers = await this.baseHeaders({ Accept: "application/json" });
    const response = await fetch(this.url("/gw/catalog"), {
      method: "GET",
      headers,
      signal,
    });
    if (!response.ok) {
      await this.throwResponseError(response, false);
    }
    return (await response.json()) as GatewayCatalogResponse;
  }

  async getCatalogSkillFile(
    slug: string,
    relativePath: string,
    signal?: AbortSignal
  ): Promise<{ text: string; contentType: string; bytes: Uint8Array }> {
    const { encodedSlug, encodedPath } = encodeCatalogSkillPath(slug, relativePath);
    const headers = await this.baseHeaders({
      Accept: "text/plain, text/markdown, application/octet-stream, */*",
    });
    const response = await fetch(this.url(`/gw/catalog/skills/${encodedSlug}/${encodedPath}`), {
      method: "GET",
      headers,
      signal,
    });
    if (!response.ok) {
      await this.throwResponseError(response, false);
    }

    let bytes: Uint8Array;
    if (typeof response.arrayBuffer === "function") {
      bytes = new Uint8Array(await response.arrayBuffer());
    } else {
      bytes = new TextEncoder().encode(await response.text());
    }
    const text = new TextDecoder("utf-8").decode(bytes);
    const contentType = response.headers.get("content-type") || "application/octet-stream";
    return { text, contentType, bytes };
  }

  async getSearchCapabilities(signal?: AbortSignal): Promise<SearchCapabilitiesResponse> {
    const headers = await this.searchHeaders({ Accept: "application/json" });
    const response = await fetch(this.url("/gw/search/capabilities"), {
      method: "GET",
      headers,
      signal,
    });
    if (!response.ok) {
      await this.throwResponseError(response, false);
    }
    return (await response.json()) as SearchCapabilitiesResponse;
  }

  async searchQuery(req: SearchQueryRequest, signal?: AbortSignal): Promise<SearchQueryResponse> {
    const headers = await this.searchHeaders({
      "Content-Type": "application/json",
      Accept: "application/json",
    });
    const response = await fetch(this.url("/gw/search/query"), {
      method: "POST",
      headers,
      body: JSON.stringify(req),
      signal,
    });
    if (!response.ok) {
      await this.throwResponseError(response, false);
    }
    return (await response.json()) as SearchQueryResponse;
  }

  async getDocumentContext(
    externalDocId: string,
    opts?: { chunkIndex?: number; window?: number; signal?: AbortSignal }
  ): Promise<DocumentContextResponse> {
    const encodedPath = encodeDocumentPath(externalDocId);
    const params = new URLSearchParams();
    if (opts?.chunkIndex !== undefined) {
      params.set("chunk_index", String(opts.chunkIndex));
    }
    if (opts?.window !== undefined) {
      params.set("window", String(opts.window));
    }
    const qs = params.toString();
    const path = `/gw/search/documents/${encodedPath}${qs ? `?${qs}` : ""}`;
    const headers = await this.searchHeaders({ Accept: "application/json" });

    const response = await fetch(this.url(path), {
      method: "GET",
      headers,
      signal: opts?.signal,
    });
    if (!response.ok) {
      await this.throwResponseError(response, false);
    }
    return (await response.json()) as DocumentContextResponse;
  }

  async streamSearchAnswer(
    req: SearchAnswerRequest,
    handlers: {
      onDelta?: (text: string) => void;
      onCitations?: (citations: SearchAnswerCitation[]) => void;
      onDone?: (resp: SearchAnswerResponse) => void;
    },
    signal?: AbortSignal
  ): Promise<SearchAnswerResponse> {
    const headers = await this.searchHeaders({
      "Content-Type": "application/json",
      Accept: "text/event-stream, application/json",
    });

    const response = await fetch(this.url("/gw/search/answer"), {
      method: "POST",
      headers,
      body: JSON.stringify({ ...req, stream: req.stream ?? true }),
      signal,
    });

    if (!response.ok) {
      await this.throwResponseError(response, false);
    }

    const contentType = (response.headers.get("content-type") || "").toLowerCase();
    if (contentType.includes("application/json")) {
      const payload = (await response.json()) as SearchAnswerResponse;
      if (payload.citations?.length) {
        handlers.onCitations?.(payload.citations);
      }
      if (payload.answer) {
        handlers.onDelta?.(payload.answer);
      }
      handlers.onDone?.(payload);
      return payload;
    }

    let provider = "";
    let answer = "";
    let citations: SearchAnswerCitation[] = [];
    let model: string | undefined;
    let tookMs: number | undefined;
    let streamError: GatewayHttpError | null = null;

    await consumeSseResponse(
      response,
      (sse) => {
        const trimmed = sse.data.trim();
        if (!trimmed || trimmed === "[DONE]") {
          return;
        }
        let parsed: Record<string, unknown>;
        try {
          parsed = JSON.parse(trimmed) as Record<string, unknown>;
        } catch {
          // Plain-text delta fallback
          answer += sse.data;
          handlers.onDelta?.(sse.data);
          return;
        }

        const eventType =
          typeof parsed.type === "string" ? parsed.type : sse.event !== "message" ? sse.event : "";

        if (eventType === "error") {
          const detail =
            typeof parsed.detail === "string"
              ? parsed.detail
              : typeof parsed.message === "string"
                ? parsed.message
                : "Search answer stream failed.";
          streamError = new GatewayHttpError(502, detail, "search_answer_stream_error");
          return;
        }

        if (typeof parsed.provider === "string") {
          provider = parsed.provider;
        }
        if (typeof parsed.model === "string") {
          model = parsed.model;
        }
        if (typeof parsed.took_ms === "number") {
          tookMs = parsed.took_ms;
        }

        if (Array.isArray(parsed.citations)) {
          citations = parsed.citations as SearchAnswerCitation[];
          handlers.onCitations?.(citations);
        }

        // Handle delta shapes: { delta }, { text }, { token }, or OpenAI choices[0].delta.content
        let deltaText = "";
        if (typeof parsed.delta === "string") {
          deltaText = parsed.delta;
        } else if (typeof parsed.text === "string" && eventType !== "done") {
          deltaText = parsed.text;
        } else if (typeof parsed.token === "string") {
          deltaText = parsed.token;
        } else if (Array.isArray(parsed.choices)) {
          const first = parsed.choices[0] as Record<string, unknown> | undefined;
          const deltaObj = first?.delta as Record<string, unknown> | undefined;
          if (typeof deltaObj?.content === "string") {
            deltaText = deltaObj.content;
          }
        }

        if (deltaText) {
          answer += deltaText;
          handlers.onDelta?.(deltaText);
        }

        if (typeof parsed.answer === "string" && (eventType === "done" || !deltaText)) {
          if (!answer && parsed.answer) {
            answer = parsed.answer;
            handlers.onDelta?.(parsed.answer);
          } else if (parsed.answer.length >= answer.length) {
            answer = parsed.answer;
          }
        }
      },
      signal
    );

    if (streamError) {
      throw streamError;
    }

    const finalResponse: SearchAnswerResponse = {
      provider: provider || "enterprise-search",
      query: req.query,
      answer,
      citations,
      model,
      took_ms: tookMs,
    };
    handlers.onDone?.(finalResponse);
    return finalResponse;
  }

  async submitSearchFeedback(req: SearchFeedbackRequest, signal?: AbortSignal): Promise<void> {
    const headers = await this.searchHeaders({
      "Content-Type": "application/json",
      Accept: "application/json",
    });
    const response = await fetch(this.url("/gw/search/feedback"), {
      method: "POST",
      headers,
      body: JSON.stringify(req),
      signal,
    });
    if (!response.ok) {
      await this.throwResponseError(response, false);
    }
  }

  // -------------------------------------------------------------------------
  // LLM Proxy (/gw/llm/v1/*)
  // -------------------------------------------------------------------------

  async listLlmModels(
    overrideToken?: string,
    signal?: AbortSignal
  ): Promise<Array<{ id: string; owned_by?: string }>> {
    const headers = await this.llmHeaders(overrideToken, { Accept: "application/json" });
    const response = await fetch(this.url("/gw/llm/v1/models"), {
      method: "GET",
      headers,
      signal,
    });
    if (!response.ok) {
      await this.throwResponseError(response, true);
    }
    const payload = (await response.json()) as
      | { data?: Array<{ id: string; owned_by?: string }> }
      | Array<{ id: string; owned_by?: string }>;
    if (Array.isArray(payload)) {
      return payload;
    }
    if (Array.isArray(payload?.data)) {
      return payload.data;
    }
    return [];
  }

  async streamChatCompletion(
    body: Record<string, unknown>,
    onEvent: (chunk: Record<string, unknown>) => void,
    signal?: AbortSignal
  ): Promise<void> {
    const headers = await this.llmHeaders(undefined, {
      "Content-Type": "application/json",
      Accept: "text/event-stream, application/json",
    });

    const response = await fetch(this.url("/gw/llm/v1/chat/completions"), {
      method: "POST",
      headers,
      body: JSON.stringify({ ...body, stream: body.stream ?? true }),
      signal,
    });

    if (!response.ok) {
      await this.throwResponseError(response, true);
    }

    const contentType = (response.headers.get("content-type") || "").toLowerCase();
    if (contentType.includes("application/json")) {
      const payload = (await response.json()) as Record<string, unknown>;
      onEvent(payload);
      return;
    }

    let doneSeen = false;
    await consumeSseResponse(
      response,
      (sse) => {
        if (doneSeen) {
          return;
        }
        const trimmed = sse.data.trim();
        if (!trimmed) {
          return;
        }
        if (trimmed === "[DONE]") {
          doneSeen = true;
          return;
        }
        let parsed: Record<string, unknown>;
        try {
          parsed = JSON.parse(trimmed) as Record<string, unknown>;
        } catch {
          return;
        }
        onEvent(parsed);
      },
      signal
    );
  }

  // -------------------------------------------------------------------------
  // Internal MCP Streamable HTTP Proxy (/gw/mcp/*)
  // -------------------------------------------------------------------------

  async mcpRequest(
    target: McpTarget,
    init: {
      method: "POST" | "GET" | "DELETE";
      body?: string;
      sessionId?: string;
      protocolVersion?: string;
      accept?: string;
      signal?: AbortSignal;
    }
  ): Promise<Response> {
    const extraHeaders: Record<string, string> = {
      Accept: init.accept ?? "application/json, text/event-stream",
    };
    if (init.body !== undefined) {
      extraHeaders["Content-Type"] = "application/json";
    }
    if (init.sessionId) {
      extraHeaders["Mcp-Session-Id"] = init.sessionId;
    }
    if (init.protocolVersion) {
      extraHeaders["MCP-Protocol-Version"] = init.protocolVersion;
    }

    const mcpToken = await this.deviceStore.getToken(`mcp:${target.serverId}`);
    if (mcpToken) {
      extraHeaders["X-MCP-Authorization"] = formatBearerToken(mcpToken);
    }

    let endpoint: string;
    if (target.kind === "catalog") {
      endpoint = `/gw/mcp/catalog/${encodeURIComponent(target.serverId)}`;
    } else {
      endpoint = "/gw/mcp/proxy";
      extraHeaders["X-MCP-Target-Url"] = target.url;
    }

    const headers = await this.baseHeaders(extraHeaders);
    return fetch(this.url(endpoint), {
      method: init.method,
      headers,
      body: init.body,
      signal: init.signal,
    });
  }
}
