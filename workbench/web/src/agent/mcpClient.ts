/**
 * Streamable HTTP MCP Client (JSON-RPC 2.0) over `GatewayClientInterface.mcpRequest`.
 *
 * Protocol & security invariants (TRD §6.2 & §6.3):
 * - Speaks Streamable HTTP (`initialize`, `notifications/initialized`, `tools/list`, `tools/call`).
 * - Handles both `application/json` and `text/event-stream` responses.
 * - Preserves `Mcp-Session-Id` and `MCP-Protocol-Version` headers bidirectionally.
 * - Strict HITL policy:
 *   - Org-Catalog MCP tools auto-approve ONLY if explicitly in `auto_approve_tools`
 *     OR (`trust_readonly_hint === true` && `annotations?.readOnlyHint === true`
 *     && `annotations?.destructiveHint !== true`).
 *   - Custom MCP tools NEVER trust server-advertised `readOnlyHint` and ALWAYS
 *     return `autoApprove: false`.
 */

import {
  GatewayHttpError,
  type GatewayClientInterface,
  type McpTarget,
  type OrgMcpServer,
  type PersonalMcpServer,
} from "../types/contracts";

export const DEFAULT_MCP_PROTOCOL_VERSION = "2025-03-26";
const MAX_TOOL_LIST_PAGES = 10;

export type McpServerTarget =
  | { kind: "catalog"; config: OrgMcpServer }
  | { kind: "custom"; config: PersonalMcpServer };

export interface McpToolDefinition {
  name: string;
  description?: string;
  inputSchema?: Record<string, unknown>;
  annotations?: {
    readOnlyHint?: boolean;
    destructiveHint?: boolean;
  };
  serverId: string;
  serverName: string;
  isCatalog: boolean;
  autoApprove: boolean;
}

interface McpSessionState {
  sessionId?: string;
  protocolVersion: string;
  initialized: boolean;
}

interface JsonRpcResponse {
  jsonrpc?: string;
  id?: string | number | null;
  result?: Record<string, unknown>;
  error?: {
    code: number;
    message: string;
    data?: unknown;
  };
}

interface RawMcpTool {
  name?: unknown;
  description?: unknown;
  inputSchema?: unknown;
  annotations?: {
    readOnlyHint?: unknown;
    destructiveHint?: unknown;
  };
}

function toGatewayTarget(server: McpServerTarget): McpTarget {
  if (server.kind === "catalog") {
    return { kind: "catalog", serverId: server.config.id };
  }
  return { kind: "custom", url: server.config.url, serverId: server.config.id };
}

function getSessionKey(server: McpServerTarget): string {
  if (server.kind === "catalog") {
    return `catalog:${server.config.id}`;
  }
  return `custom:${server.config.id}:${server.config.url}`;
}

function parseSseJsonRpcMessages(sseText: string): JsonRpcResponse[] {
  const messages: JsonRpcResponse[] = [];
  const blocks = sseText.replace(/\r\n/g, "\n").split(/\n\n+/);

  for (const block of blocks) {
    const dataLines: string[] = [];
    for (const rawLine of block.split("\n")) {
      if (rawLine.startsWith("data:")) {
        const value = rawLine.slice(5);
        dataLines.push(value.startsWith(" ") ? value.slice(1) : value);
      }
    }
    if (dataLines.length === 0) {
      continue;
    }
    const payload = dataLines.join("\n").trim();
    if (!payload || payload === "[DONE]") {
      continue;
    }
    try {
      const parsed = JSON.parse(payload) as JsonRpcResponse | JsonRpcResponse[];
      if (Array.isArray(parsed)) {
        messages.push(...parsed);
      } else if (parsed && typeof parsed === "object") {
        messages.push(parsed);
      }
    } catch {
      // Ignore non-JSON keepalive or comment payloads inside SSE stream
    }
  }

  return messages;
}

function pickJsonRpcResponse(
  messages: JsonRpcResponse[],
  expectedId: number
): JsonRpcResponse | null {
  for (const msg of messages) {
    if (msg.id === expectedId) {
      return msg;
    }
  }
  // Fallback: last message with result or error (some servers omit/stringify id)
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (msg.result !== undefined || msg.error !== undefined) {
      return msg;
    }
  }
  return null;
}

function formatMcpCallContent(result: Record<string, unknown>): string {
  const content = result.content;
  if (Array.isArray(content)) {
    const parts: string[] = [];
    for (const item of content) {
      if (!item || typeof item !== "object") {
        parts.push(String(item));
        continue;
      }
      const record = item as Record<string, unknown>;
      if (record.type === "text" && typeof record.text === "string") {
        parts.push(record.text);
      } else if (record.type === "resource" && record.resource && typeof record.resource === "object") {
        const res = record.resource as Record<string, unknown>;
        if (typeof res.text === "string") {
          parts.push(res.text);
        } else if (typeof res.uri === "string") {
          parts.push(`[Resource: ${res.uri}]`);
        } else {
          parts.push(JSON.stringify(res));
        }
      } else if (record.type === "image") {
        const mime = typeof record.mimeType === "string" ? record.mimeType : "image/*";
        parts.push(`[MCP image content (${mime})]`);
      } else {
        parts.push(JSON.stringify(record));
      }
    }
    return parts.join("\n");
  }

  if (typeof result.text === "string") {
    return result.text;
  }

  return JSON.stringify(result);
}

/**
 * Evaluates strict HITL auto-approval policy for a discovered MCP tool.
 * - Custom MCP servers: ALWAYS `false` (never trust `readOnlyHint`).
 * - Org-Catalog MCP servers: `true` ONLY when listed in `auto_approve_tools`
 *   OR (`trust_readonly_hint === true` AND `annotations?.readOnlyHint === true`
 *   AND `annotations?.destructiveHint !== true`).
 */
export function evaluateMcpToolAutoApprove(
  server: McpServerTarget,
  toolName: string,
  annotations?: { readOnlyHint?: boolean; destructiveHint?: boolean }
): boolean {
  if (server.kind !== "catalog") {
    // SECURITY INVARIANT: Custom MCP servers NEVER trust readOnlyHint and NEVER auto-approve.
    return false;
  }

  const allowlisted = Array.isArray(server.config.auto_approve_tools)
    ? server.config.auto_approve_tools.includes(toolName)
    : false;
  if (allowlisted) {
    return true;
  }

  if (
    server.config.trust_readonly_hint === true &&
    annotations?.readOnlyHint === true &&
    annotations?.destructiveHint !== true
  ) {
    return true;
  }

  return false;
}

export class WorkbenchMcpClient {
  private readonly gateway: GatewayClientInterface;
  private readonly sessions = new Map<string, McpSessionState>();
  private nextRequestId = 1;

  constructor(gateway: GatewayClientInterface) {
    this.gateway = gateway;
  }

  /**
   * Returns true if and only if the tool is permitted to execute without an
   * explicit user HITL approval card. Defensively rejects any non-catalog tool.
   */
  shouldAutoApprove(tool: McpToolDefinition): boolean {
    if (!tool.isCatalog) {
      return false;
    }
    return tool.autoApprove === true;
  }

  /**
   * Returns current session metadata for a server (useful for diagnostics/tests).
   */
  getSessionState(server: McpServerTarget): { sessionId?: string; protocolVersion: string } | null {
    const state = this.sessions.get(getSessionKey(server));
    if (!state) return null;
    return {
      sessionId: state.sessionId,
      protocolVersion: state.protocolVersion,
    };
  }

  /**
   * Closes an active Streamable HTTP MCP session via `DELETE` (best-effort).
   */
  async closeSession(server: McpServerTarget, signal?: AbortSignal): Promise<void> {
    const key = getSessionKey(server);
    const state = this.sessions.get(key);
    this.sessions.delete(key);
    if (!state?.sessionId) {
      return;
    }
    try {
      await this.gateway.mcpRequest(toGatewayTarget(server), {
        method: "DELETE",
        sessionId: state.sessionId,
        protocolVersion: state.protocolVersion,
        signal,
      });
    } catch {
      // Ignore cleanup errors on session teardown
    }
  }

  /**
   * Discovers all tools exposed by an Org-Catalog or Custom MCP server and tags
   * each tool with its strict `autoApprove` policy flag.
   */
  async listTools(
    server: McpServerTarget,
    signal?: AbortSignal
  ): Promise<McpToolDefinition[]> {
    await this.ensureInitialized(server, signal);

    const discovered: McpToolDefinition[] = [];
    let cursor: string | undefined;

    for (let page = 0; page < MAX_TOOL_LIST_PAGES; page++) {
      const params: Record<string, unknown> = cursor ? { cursor } : {};
      const result = await this.rpcCallWithSessionRetry(server, "tools/list", params, signal);
      const rawTools = Array.isArray(result.tools) ? (result.tools as RawMcpTool[]) : [];

      for (const raw of rawTools) {
        if (!raw || typeof raw.name !== "string" || !raw.name.trim()) {
          continue;
        }
        const name = raw.name.trim();
        const annotations =
          raw.annotations && typeof raw.annotations === "object"
            ? {
                readOnlyHint:
                  typeof raw.annotations.readOnlyHint === "boolean"
                    ? raw.annotations.readOnlyHint
                    : undefined,
                destructiveHint:
                  typeof raw.annotations.destructiveHint === "boolean"
                    ? raw.annotations.destructiveHint
                    : undefined,
              }
            : undefined;

        const isCatalog = server.kind === "catalog";
        const autoApprove = evaluateMcpToolAutoApprove(server, name, annotations);

        discovered.push({
          name,
          description: typeof raw.description === "string" ? raw.description : undefined,
          inputSchema:
            raw.inputSchema && typeof raw.inputSchema === "object"
              ? (raw.inputSchema as Record<string, unknown>)
              : undefined,
          annotations,
          serverId: server.config.id,
          serverName: server.config.name,
          isCatalog,
          autoApprove,
        });
      }

      const nextCursor = typeof result.nextCursor === "string" && result.nextCursor ? result.nextCursor : undefined;
      if (!nextCursor) {
        break;
      }
      cursor = nextCursor;
    }

    return discovered;
  }

  /**
   * Invokes a tool on an Org-Catalog or Custom MCP server via Streamable HTTP
   * JSON-RPC `tools/call`.
   */
  async callTool(
    server: McpServerTarget,
    toolName: string,
    args: Record<string, unknown>,
    signal?: AbortSignal
  ): Promise<{ text: string; isError: boolean }> {
    await this.ensureInitialized(server, signal);

    const result = await this.rpcCallWithSessionRetry(
      server,
      "tools/call",
      {
        name: toolName,
        arguments: args ?? {},
      },
      signal
    );

    const text = formatMcpCallContent(result);
    const isError = result.isError === true;
    return { text, isError };
  }

  private async ensureInitialized(
    server: McpServerTarget,
    signal?: AbortSignal
  ): Promise<McpSessionState> {
    const key = getSessionKey(server);
    const existing = this.sessions.get(key);
    if (existing?.initialized) {
      return existing;
    }

    const state: McpSessionState = {
      protocolVersion: DEFAULT_MCP_PROTOCOL_VERSION,
      initialized: false,
    };
    this.sessions.set(key, state);

    const result = await this.rpcCall(
      server,
      state,
      "initialize",
      {
        protocolVersion: state.protocolVersion,
        capabilities: {},
        clientInfo: {
          name: "ai-workbench",
          version: "1.0.0",
        },
      },
      signal
    );

    if (typeof result.protocolVersion === "string" && result.protocolVersion.trim()) {
      state.protocolVersion = result.protocolVersion.trim();
    }
    state.initialized = true;

    // Best-effort JSON-RPC notification `notifications/initialized`
    try {
      const notifResponse = await this.gateway.mcpRequest(toGatewayTarget(server), {
        method: "POST",
        body: JSON.stringify({
          jsonrpc: "2.0",
          method: "notifications/initialized",
        }),
        sessionId: state.sessionId,
        protocolVersion: state.protocolVersion,
        accept: "application/json, text/event-stream",
        signal,
      });
      this.captureSessionHeaders(state, notifResponse);
    } catch {
      // Some MCP servers do not require or handle notifications/initialized
    }

    return state;
  }

  private async rpcCallWithSessionRetry(
    server: McpServerTarget,
    method: string,
    params: Record<string, unknown>,
    signal?: AbortSignal
  ): Promise<Record<string, unknown>> {
    const key = getSessionKey(server);
    const state = this.sessions.get(key) ?? (await this.ensureInitialized(server, signal));

    try {
      return await this.rpcCall(server, state, method, params, signal);
    } catch (err) {
      // Streamable HTTP spec: HTTP 404 with an existing Mcp-Session-Id indicates session expiry -> re-init once
      if (err instanceof GatewayHttpError && err.status === 404 && state.sessionId) {
        this.sessions.delete(key);
        const refreshed = await this.ensureInitialized(server, signal);
        return await this.rpcCall(server, refreshed, method, params, signal);
      }
      throw err;
    }
  }

  private async rpcCall(
    server: McpServerTarget,
    state: McpSessionState,
    method: string,
    params: Record<string, unknown>,
    signal?: AbortSignal
  ): Promise<Record<string, unknown>> {
    const requestId = this.nextRequestId++;
    const payload = JSON.stringify({
      jsonrpc: "2.0",
      id: requestId,
      method,
      params,
    });

    const response = await this.gateway.mcpRequest(toGatewayTarget(server), {
      method: "POST",
      body: payload,
      sessionId: state.sessionId,
      protocolVersion: state.protocolVersion,
      accept: "application/json, text/event-stream",
      signal,
    });

    this.captureSessionHeaders(state, response);

    if (!response.ok) {
      let detail = `MCP server "${server.config.name}" returned HTTP ${response.status}`;
      try {
        const bodyText = await response.text();
        if (bodyText.trim()) {
          detail = `${detail}: ${bodyText.slice(0, 400)}`;
        }
      } catch {
        // Ignore body read error
      }
      throw new GatewayHttpError(response.status, detail);
    }

    const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
    const rawBody = await response.text();
    let rpcResponse: JsonRpcResponse | null = null;

    if (contentType.includes("text/event-stream")) {
      const messages = parseSseJsonRpcMessages(rawBody);
      rpcResponse = pickJsonRpcResponse(messages, requestId);
    } else if (rawBody.trim()) {
      const parsed = JSON.parse(rawBody) as JsonRpcResponse | JsonRpcResponse[];
      const messages = Array.isArray(parsed) ? parsed : [parsed];
      rpcResponse = pickJsonRpcResponse(messages, requestId);
    }

    if (!rpcResponse) {
      throw new Error(
        `MCP server "${server.config.name}" returned an empty or unreadable JSON-RPC response for "${method}".`
      );
    }

    if (rpcResponse.error) {
      throw new Error(
        `MCP JSON-RPC error (${rpcResponse.error.code}): ${rpcResponse.error.message}`
      );
    }

    return (rpcResponse.result ?? {}) as Record<string, unknown>;
  }

  private captureSessionHeaders(state: McpSessionState, response: Response): void {
    const sessionId = response.headers.get("mcp-session-id");
    if (sessionId && sessionId.trim()) {
      state.sessionId = sessionId.trim();
    }
    const protocolVersion = response.headers.get("mcp-protocol-version");
    if (protocolVersion && protocolVersion.trim()) {
      state.protocolVersion = protocolVersion.trim();
    }
  }
}
