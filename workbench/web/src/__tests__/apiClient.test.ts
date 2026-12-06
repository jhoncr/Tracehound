import { afterEach, describe, expect, it, vi } from "vitest";
import {
  apiRequest,
  buildApiHeaders,
  buildLoginRedirectUrl,
  consumeSseResponse,
  parseAgentSseFrame,
  readCookie,
  setCachedCsrfToken,
  setRedirectOnUnauthorized,
  terminateAdminSandbox,
  upsertAdminMcpCatalog,
} from "../api/client";
import type { AgentSSEEvent } from "../api/types";

function makeSseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

describe("API Client CSRF & Auth Guards", () => {
  afterEach(() => {
    setCachedCsrfToken(null);
    setRedirectOnUnauthorized(true);
    vi.restoreAllMocks();
  });

  it("reads wb_csrf cookie value accurately", () => {
    expect(readCookie("wb_csrf", "foo=bar; wb_csrf=tok%2F123; other=1")).toBe("tok/123");
    expect(readCookie("wb_csrf", "foo=bar")).toBeNull();
  });

  it("attaches X-CSRF-Token on state-changing HTTP methods only", () => {
    setCachedCsrfToken("csrf-secret-xyz");

    const getHeaders = buildApiHeaders("GET");
    expect(getHeaders.get("X-CSRF-Token")).toBeNull();

    for (const method of ["POST", "PUT", "PATCH", "DELETE"]) {
      const headers = buildApiHeaders(method, undefined, true);
      expect(headers.get("X-CSRF-Token")).toBe("csrf-secret-xyz");
      expect(headers.get("Content-Type")).toBe("application/json");
    }
  });

  it("builds safe relative return_to login redirect URLs and blocks open-redirect tricks", () => {
    expect(buildLoginRedirectUrl("/rooms/123?tab=chat")).toBe(
      "/v1/auth/login?return_to=%2Frooms%2F123%3Ftab%3Dchat"
    );
    // Reject protocol-relative, backslash, absolute, and CR/LF open redirects
    expect(buildLoginRedirectUrl("//evil.example/steal")).toBe(
      "/v1/auth/login?return_to=%2F"
    );
    expect(buildLoginRedirectUrl("/\\evil.com")).toBe(
      "/v1/auth/login?return_to=%2F"
    );
    expect(buildLoginRedirectUrl("/rooms\r\nSet-Cookie: a=1")).toBe(
      "/v1/auth/login?return_to=%2F"
    );
    expect(buildLoginRedirectUrl("https://evil.com")).toBe(
      "/v1/auth/login?return_to=%2F"
    );
  });

  it("sends credentials: include and X-CSRF-Token via apiRequest", async () => {
    setCachedCsrfToken("token-999");
    const fetchMock = vi.fn(async () => {
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    const data = await apiRequest<{ ok: boolean }>("/v1/rooms", {
      method: "POST",
      body: JSON.stringify({ name: "Test Room" }),
    });

    expect(data.ok).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.credentials).toBe("include");
    const headers = init.headers as Headers;
    expect(headers.get("X-CSRF-Token")).toBe("token-999");
  });

  it("parses structured TRD §8.1 error envelopes on non-2xx", async () => {
    setRedirectOnUnauthorized(false);
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            error: {
              code: "QUOTA_EXCEEDED",
              message: "Room storage quota exceeded",
              request_id: "req-42",
            },
          }),
          { status: 413, headers: { "Content-Type": "application/json" } }
        )
      )
    );

    await expect(apiRequest("/v1/rooms/r1/artifacts/uploads/init", { method: "POST" })).rejects.toMatchObject({
      status: 413,
      code: "QUOTA_EXCEEDED",
      message: "Room storage quota exceeded",
      requestId: "req-42",
    });
  });
});

describe("Agent SSE Wire Protocol Parser (TRD §6.3)", () => {
  it("parses multi-chunk SSE stream including heartbeats, tool calls, sandbox output, approvals, and citations", async () => {
    const res = makeSseResponse([
      ": keepalive\n\n",
      'id: 1\nevent: turn_started\ndata: {"turn_id":"t1","message_id":"m1","chat_id":"c1"}\n\n',
      'id: 2\nevent: thinking\ndata: {"delta":"Planning search..."}\n\n',
      'id: 3\nevent: text_delta\ndata: {"delta":"Hello "}\n\n',
      'id: 4\nevent: token_delta\ndata: {"delta":"world [1]"}\n\n',
      'id: 5\nevent: tool_call\ndata: {"tool_call_id":"tc1","source":"sandbox","tool_name":"exec_shell","arguments":{"command":"python3 a.py"}}\n\n',
      'id: 6\nevent: sandbox_output\ndata: {"tool_call_id":"tc1","stream":"stdout","chunk":"42\\n"}\n\n',
      'id: 7\nevent: tool_result\ndata: {"tool_call_id":"tc1","status":"ok","summary":"exit 0","truncated":false}\n\n',
      'id: 8\nevent: approval_required\ndata: {"approval_id":"ap1","tool_call_id":"tc2","mcp_server_id":"s1","server_name":"Jira","tool_name":"create_issue","arguments":{"summary":"Outage"},"arguments_sha256":"abc123","expires_at":"2026-12-05T01:00:00Z"}\n\n',
      'id: 9\nevent: citation\ndata: {"index":1,"source":"room_artifact","title":"runbook.pdf","artifact_id":"a1","page_number":4}\n\n',
      'id: 10\nevent: artifact_created\ndata: {"artifact_id":"a2","name":"chart.html","kind":"html","version":1}\n\n',
      'id: 11\nevent: turn_completed\ndata: {"turn_id":"t1","message_id":"m1","status":"awaiting_approval"}\n\n',
    ]);

    const events: AgentSSEEvent[] = [];
    await consumeSseResponse(res, (frame) => {
      const parsed = parseAgentSseFrame(frame);
      if (parsed) events.push(parsed);
    });

    expect(events.map((e) => e.event)).toEqual([
      "turn_started",
      "thinking",
      "text_delta",
      "token_delta",
      "tool_call",
      "sandbox_output",
      "tool_result",
      "approval_required",
      "citation",
      "artifact_created",
      "turn_completed",
    ]);

    const approvalEvent = events.find((e) => e.event === "approval_required");
    expect(approvalEvent?.event === "approval_required" && approvalEvent.data.arguments_sha256).toBe(
      "abc123"
    );
  });
});

describe("Admin API Route Parity", () => {
  afterEach(() => {
    setCachedCsrfToken(null);
    vi.restoreAllMocks();
  });

  it("calls POST /v1/admin/sandboxes/{id}/terminate for terminateAdminSandbox", async () => {
    setCachedCsrfToken("csrf-admin");
    const fetchMock = vi.fn(async () => {
      return new Response(JSON.stringify({ sandbox_id: "sb-1", status: "terminated" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    await terminateAdminSandbox("sb-1");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/v1/admin/sandboxes/sb-1/terminate");
    expect(init.method).toBe("POST");
    expect((init.headers as Headers).get("X-CSRF-Token")).toBe("csrf-admin");
  });

  it("dispatches POST for catalog create and PATCH /v1/admin/mcp-catalog/{id} for update", async () => {
    setCachedCsrfToken("csrf-admin");
    const fetchMock = vi.fn(async () => {
      return new Response(JSON.stringify({ id: "srv-1", name: "Jira" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    await upsertAdminMcpCatalog({
      slug: "jira",
      name: "Jira",
      url: "https://jira.corp.internal/mcp",
      transport: "streamable_http",
      auth_mode: "okta_passthrough",
      tool_policy: { auto_approve_tools: [], trust_readonly_hint: false },
    });
    await upsertAdminMcpCatalog({
      id: "srv-1",
      slug: "jira",
      name: "Jira Updated",
      url: "https://jira.corp.internal/mcp",
      transport: "streamable_http",
      auth_mode: "okta_passthrough",
      tool_policy: { auto_approve_tools: ["get_issue"], trust_readonly_hint: true },
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [createUrl, createInit] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(createUrl).toBe("/v1/admin/mcp-catalog");
    expect(createInit.method).toBe("POST");

    const [patchUrl, patchInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
    expect(patchUrl).toBe("/v1/admin/mcp-catalog/srv-1");
    expect(patchInit.method).toBe("PATCH");
    const patchBody = JSON.parse(String(patchInit.body));
    expect(patchBody.id).toBeUndefined();
    expect(patchBody.slug).toBeUndefined();
    expect(patchBody.name).toBe("Jira Updated");
  });
});
