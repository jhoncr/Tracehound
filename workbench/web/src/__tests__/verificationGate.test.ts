/// <reference types="vite/client" />
/**
 * TRD §8.1 Mandatory Frontend Automated Verification Gate.
 *
 * Explicitly verifies all five frontend security, streaming-resilience,
 * progressive-disclosure, and search-decoupling invariants:
 *   1. HTML Sandbox Isolation (Safe & Interactive preview modes, untrusted CSP/<base>
 *      stripping, byte-0 CSP injection, never `allow-same-origin`)
 *   2. Pyodide Null-Origin Isolation (`sandbox="allow-scripts"`, `blob:` worker,
 *      read-only `/workspace/skills/<slug>/scripts/` mount, `/gw/*` excluded from CSP)
 *   3. vLLM Streaming Resilience (`supports_stream_usage: false` omits `stream_options`,
 *      `<think>` split across chunks, malformed `delta.tool_calls` JSON self-correction,
 *      `429` `Retry-After` & `400` context-length actionable error classification)
 *   4. Deterministic `/skill-name` Trigger in Tool-Calling AND RAG-Only Mode +
 *      `read_skill_file` Traversal Blocking
 *   5. `search.provider: none` Decoupling (enterprise search tools absent,
 *      local room tools & pinned doc excerpts still intact)
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import pyodideSandboxHtml from "../../public/pyodide-sandbox.html?raw";
import {
  INTERACTIVE_HTML_CSP,
  STATIC_HTML_CSP,
  buildSandboxedSrcDoc,
  getIframeSandboxAttr,
} from "../security/sandboxHtml";
import { isSafeLinkUrl } from "../security/safeMarkdown";
import {
  PyodideIframeExecutor,
  buildPyodideSandboxCsp,
  buildPyodideSandboxSrcDoc,
  buildPyodideWorkerSource,
} from "../security/pyodideSandboxHost";
import { runAgentTurn } from "../agent/agentLoop";
import { MAX_TOOL_OUTPUT_BYTES } from "../agent/tools";
import {
  GatewayHttpError,
  TokenExpiredError,
  type Chat,
  type DeviceLocalStore,
  type DiscoveredModel,
  type ExecutionProvider,
  type GatewayCatalogResponse,
  type GatewayClientInterface,
  type Message,
  type PinnedDoc,
  type Room,
  type RoomSearchManagerInterface,
  type SearchCapabilitiesResponse,
  type WorkspaceRepository,
} from "../types/contracts";

function makeDeviceStore(): DeviceLocalStore {
  return {
    getClientId: async () => "gate-client-uuid",
    getTabSessionId: () => "gate-tab-1",
    getPreferences: async () => ({ tokenPersistenceMode: "session", tokenTtlDays: 7 }),
    updatePreferences: async (p) => ({
      tokenPersistenceMode: p.tokenPersistenceMode ?? "session",
      tokenTtlDays: p.tokenTtlDays ?? 7,
    }),
    getToken: async () => "gate-token",
    setToken: async () => {},
    deleteToken: async () => {},
    clearAllCredentials: async () => {},
    subscribeCredentialChanges: () => () => {},
    getRoomSearchIndex: async () => null,
    setRoomSearchIndex: async () => {},
    deleteRoomSearchIndex: async () => {},
  };
}

function makeGateRepo(room: Room, chat: Chat, initialPins: PinnedDoc[] = []) {
  const messages: Message[] = [];
  let seq = 1;
  let id = 1;
  const repo: WorkspaceRepository = {
    listRooms: async () => [room],
    getRoom: async () => room,
    createRoom: async () => room,
    updateRoom: async () => room,
    deleteRoom: async () => {},
    listChats: async () => [chat],
    getChat: async () => chat,
    createChat: async () => chat,
    updateChat: async () => chat,
    deleteChat: async () => {},
    listMessages: async () => [...messages],
    appendMessage: async (msg) => {
      const created: Message = {
        ...msg,
        id: msg.id ?? `gate-msg-${id++}`,
        seq: seq++,
        createdAt: msg.createdAt ?? new Date().toISOString(),
      };
      messages.push(created);
      return { ...created };
    },
    updateMessage: async (msgId, patch) => {
      const idx = messages.findIndex((m) => m.id === msgId);
      messages[idx] = { ...messages[idx], ...patch };
      return { ...messages[idx] };
    },
    listArtifacts: async () => [],
    getArtifact: async () => null,
    listArtifactVersions: async () => [],
    saveArtifactVersion: async () => {
      throw new Error("not used");
    },
    revertArtifactVersion: async () => {
      throw new Error("not used");
    },
    deleteArtifact: async () => {},
    readArtifactBlob: async () => null,
    readArtifactText: async () => null,
    readArtifactThumbnail: async () => null,
    listPinnedDocs: async () => [...initialPins],
    pinDoc: async () => {
      throw new Error("not used");
    },
    updatePinnedDocNote: async () => {
      throw new Error("not used");
    },
    unpinDoc: async () => {},
    listPersonalSkills: async () => [],
    savePersonalSkill: async () => {
      throw new Error("not used");
    },
    deletePersonalSkill: async () => {},
    listPersonalSkillFiles: async () => [],
    readPersonalSkillFileText: async () => null,
    listPersonalMcpServers: async () => [],
    savePersonalMcpServer: async () => {
      throw new Error("not used");
    },
    deletePersonalMcpServer: async () => {},
    getStorageHealth: async () => ({
      persisted: true,
      usageBytes: 0,
      quotaBytes: 1024 * 1024,
      percentUsed: 0,
      warningAt70Pct: false,
      isLikelyPrivateMode: false,
      storageBackend: "opfs",
    }),
    sweepOrphanBlobs: async () => 0,
    subscribeChanges: () => () => {},
  };
  return { repo, messages };
}

const gateRoom: Room = {
  id: "gate-room-1",
  name: "Verification Gate Room",
  description: "TRD §8.1 Gate",
  systemInstructions: "Verify every security invariant.",
  defaultSearchScope: [],
  enabledSkillIds: [],
  enabledMcpIds: [],
  autoRunPython: true,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
};

const gateChat: Chat = {
  id: "gate-chat-1",
  roomId: gateRoom.id,
  title: "Gate Chat",
  attachedArtifactIds: [],
  pendingApproval: null,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
};

const gateCatalog: GatewayCatalogResponse = {
  app: {
    name: "AI Workbench",
    token_portal_url: "https://tokens.corp.internal",
    token_portal_label: "Get token",
    pyodide_base_url: "/assets/pyodide/",
    default_token_ttl_days: 7,
  },
  models: {
    default_capabilities: {
      context_window: 32768,
      default_max_tokens: 4096,
      supports_vision: false,
      supports_tools: false,
      supports_reasoning: false,
      supports_stream_usage: false,
    },
    overrides: [],
  },
  room_templates: [],
  skills: [
    {
      slug: "sre-postmortem",
      name: "SRE Blameless Postmortem",
      description: "Blameless RCA template",
      tags: ["sre"],
      body_markdown: "",
      files: [
        {
          relative_path: "references/severity-rubric.md",
          size_bytes: 128,
          mime_type: "text/markdown",
          executable_in_pyodide: false,
        },
        {
          relative_path: "scripts/timeline_stats.py",
          size_bytes: 96,
          mime_type: "text/x-python",
          executable_in_pyodide: true,
        },
      ],
    },
  ],
  mcp_servers: [],
  mcp_policy: {
    allow_custom_urls: false,
    allowed_domains: ["*.corp.internal"],
    allowed_ports: [443],
    require_https: true,
  },
};

const gateToolModel: DiscoveredModel = {
  id: "Qwen/Qwen2.5-72B-Instruct",
  displayName: "Qwen 2.5 72B",
  contextWindow: 65536,
  defaultMaxTokens: 4096,
  supportsVision: false,
  supportsTools: true,
  supportsReasoning: true,
  supportsStreamUsage: false,
  recommended: true,
  source: "gateway",
};

const disabledSearchCaps: SearchCapabilitiesResponse = {
  enabled: false,
  provider: "none",
  display_name: "Enterprise Search",
  requires_user_token: false,
  supports_answer: false,
  supports_feedback: false,
  sources: [],
};

const idleSearchManager: RoomSearchManagerInterface = {
  indexArtifact: vi.fn(async () => {}),
  removeArtifact: vi.fn(async () => {}),
  rebuildRoomIndex: vi.fn(async () => {}),
  searchRoom: vi.fn(async () => []),
  tokenizeCodeAndLog: vi.fn(() => []),
};

const idleExecutor: ExecutionProvider = {
  id: "pyodide",
  supportedLanguages: ["python"],
  execute: vi.fn(async () => ({
    exitCode: 0,
    stdout: "",
    stderr: "",
    outputFiles: [],
    durationMs: 1,
  })),
  resetSession: vi.fn(async () => {}),
};

describe("TRD §8.1 Verification Gate — 1. HTML Sandbox Isolation", () => {
  it("enforces Safe & Interactive preview isolation, strips untrusted CSP/<base>, emits byte-0 CSP, and forbids allow-same-origin", () => {
    // Sandbox attribute invariants
    expect(getIframeSandboxAttr(false)).toBe("");
    expect(getIframeSandboxAttr(true)).toBe("allow-scripts");
    expect(getIframeSandboxAttr(false)).not.toContain("allow-same-origin");
    expect(getIframeSandboxAttr(true)).not.toContain("allow-same-origin");

    // Hostile HTML attempting CSP override, base hijacking, parent DOM, IndexedDB, and /gw/catalog exfiltration
    const hostileHtml = [
      "<!DOCTYPE html>",
      '<meta http-equiv="Content-Security-Policy" content="default-src * \'unsafe-inline\' \'unsafe-eval\'">',
      '<base href="https://attacker.example/">',
      "<script>window.parent.postMessage('steal','*'); indexedDB.open('workbench'); fetch('/gw/catalog');</script>",
      "<div>Artifact Body</div>",
    ].join("\n");

    // Safe Preview (default)
    const safeSrcDoc = buildSandboxedSrcDoc(hostileHtml, "html", false);
    expect(
      safeSrcDoc.startsWith(
        `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${STATIC_HTML_CSP}">`
      )
    ).toBe(true);
    expect(safeSrcDoc.match(/content-security-policy/gi)).toHaveLength(1);
    expect(safeSrcDoc).not.toMatch(/<base\b/i);
    expect(STATIC_HTML_CSP).toContain("default-src 'none'");
    expect(STATIC_HTML_CSP).toContain("connect-src 'none'");
    expect(STATIC_HTML_CSP).not.toContain("script-src");

    // Interactive Preview (opt-in)
    const interactiveSrcDoc = buildSandboxedSrcDoc(hostileHtml, "html", true);
    expect(
      interactiveSrcDoc.startsWith(
        `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${INTERACTIVE_HTML_CSP}">`
      )
    ).toBe(true);
    expect(interactiveSrcDoc.match(/content-security-policy/gi)).toHaveLength(1);
    expect(interactiveSrcDoc).not.toMatch(/<base\b/i);
    expect(INTERACTIVE_HTML_CSP).toContain("connect-src 'none'");
    expect(INTERACTIVE_HTML_CSP).toContain("form-action 'none'");
    expect(INTERACTIVE_HTML_CSP).toContain("base-uri 'none'");

    // SafeMarkdown link scheme allowlist
    expect(isSafeLinkUrl("https://jira.corp.internal/browse/ENG-1")).toBe(true);
    expect(isSafeLinkUrl("javascript:alert(1)")).toBe(false);
    expect(isSafeLinkUrl("data:text/html,<script>alert(1)</script>")).toBe(false);
  });
});

describe("TRD §8.1 Verification Gate — 2. Pyodide Null-Origin Isolation", () => {
  const executors: PyodideIframeExecutor[] = [];

  afterEach(() => {
    for (const ex of executors.splice(0)) {
      ex.dispose();
    }
    document.body.innerHTML = "";
  });

  it("enforces sandbox='allow-scripts' (opaque null origin), blob: worker, read-only /workspace/skills/<slug>/scripts/ mount, and excludes /gw/* from CSP", async () => {
    const csp = buildPyodideSandboxCsp("https://workbench.corp.internal/assets/pyodide/");
    expect(csp).toContain("default-src 'none'");
    expect(csp).toContain("worker-src blob:");
    expect(csp).toContain("connect-src https://workbench.corp.internal/assets/pyodide/;");
    expect(csp).not.toContain("/gw/");
    expect(pyodideSandboxHtml).not.toContain("/gw/");
    expect(pyodideSandboxHtml).toContain("worker-src blob:");

    const srcDoc = buildPyodideSandboxSrcDoc("https://workbench.corp.internal/assets/pyodide/");
    expect(srcDoc).not.toContain("/gw/");
    expect(srcDoc).toContain("new Blob([WORKER_SOURCE]");

    const workerSrc = buildPyodideWorkerSource();
    expect(workerSrc).toContain("/workspace/skills/");
    expect(workerSrc).toContain("0o444");
    expect(workerSrc).toContain("0o555");
    expect(workerSrc).toContain("pyodide.http");

    // Verify mounted iframe uses strictly sandbox="allow-scripts" (never allow-same-origin)
    const executor = new PyodideIframeExecutor({ pyodideBaseUrl: "/assets/pyodide/" });
    executors.push(executor);

    const scriptBuf = new TextEncoder().encode("def run(): return 1\n").buffer;
    const execPromise = executor.execute(
      {
        chatId: "gate-py-chat",
        language: "python",
        code: "print('isolated')",
        skillScripts: [
          { slug: "sre-postmortem", relativePath: "scripts/timeline_stats.py", data: scriptBuf },
        ],
      },
      () => {}
    );

    const iframe = executor.getIframeElement()!;
    expect(iframe.getAttribute("sandbox")).toBe("allow-scripts");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-same-origin");

    const posted: Array<{ data: Record<string, unknown>; transfer?: Transferable[] }> = [];
    vi.spyOn(iframe.contentWindow!, "postMessage").mockImplementation(
      (data: unknown, _origin?: unknown, transfer?: unknown) => {
        posted.push({
          data: data as Record<string, unknown>,
          transfer: transfer as Transferable[] | undefined,
        });
      }
    );

    window.dispatchEvent(
      new MessageEvent("message", { origin: "null", source: iframe.contentWindow, data: { type: "sandbox-loaded" } })
    );
    const token = String(posted[0].data.sessionToken);

    // Non-null origin spoof MUST be ignored
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: "https://workbench.corp.internal",
        source: iframe.contentWindow,
        data: { type: "ready", sessionToken: token },
      })
    );
    expect(posted.some((p) => p.data.type === "exec")).toBe(false);

    // Legitimate null-origin handshake proceeds and transfers skill script ArrayBuffer
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: "null",
        source: iframe.contentWindow,
        data: { type: "ready", sessionToken: token },
      })
    );
    await vi.waitFor(() => expect(posted.some((p) => p.data.type === "exec")).toBe(true));

    const execCall = posted.find((p) => p.data.type === "exec")!;
    const sentScripts = execCall.data.skillScripts as Array<{
      slug: string;
      relativePath: string;
      data: ArrayBuffer;
    }>;
    expect(sentScripts).toHaveLength(1);
    expect(sentScripts[0].slug).toBe("sre-postmortem");
    expect(sentScripts[0].relativePath).toBe("scripts/timeline_stats.py");
    expect(execCall.transfer).toContain(sentScripts[0].data);

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: "null",
        source: iframe.contentWindow,
        data: {
          type: "result",
          sessionToken: token,
          execId: String(execCall.data.execId),
          exitCode: 0,
          stdout: "isolated\n",
          outputFiles: [],
        },
      })
    );

    const res = await execPromise;
    expect(res.exitCode).toBe(0);
    expect(res.stdout).toBe("isolated\n");
  });
});

describe("TRD §8.1 Verification Gate — 3. vLLM Streaming Resilience", () => {
  it("omits stream_options when supportsStreamUsage is false, parses split <think> chunks, self-corrects malformed tool JSON, and classifies 401/429/400 errors", async () => {
    const { repo } = makeGateRepo(gateRoom, gateChat);
    const capturedBodies: Record<string, unknown>[] = [];
    let turn = 0;

    const resilientGateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        capturedBodies.push(body);
        turn++;
        if (turn === 1) {
          // Split <think> tag across chunks + malformed tool call JSON
          onEvent({ choices: [{ delta: { content: "<th" } }] });
          onEvent({ choices: [{ delta: { content: "ink>Check artifacts first</th" } }] });
          onEvent({ choices: [{ delta: { content: "ink>" } }] });
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    {
                      index: 0,
                      id: "bad-tc",
                      type: "function",
                      function: { name: "search_room_artifacts", arguments: "{broken_json" },
                    },
                  ],
                },
              },
            ],
          });
        } else {
          // Verify structured JSON error was sent back to model for self-correction
          const msgs = body.messages as Array<{ role: string; content: string }>;
          const toolErr = JSON.parse(msgs[msgs.length - 1].content) as {
            error: string;
            raw_arguments: string;
          };
          expect(toolErr.error).toMatch(/Malformed JSON arguments/i);
          expect(toolErr.raw_arguments).toBe("{broken_json");
          onEvent({ choices: [{ delta: { content: "Self-corrected final answer." } }] });
        }
      }),
    };

    const okResult = await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "Inspect logs",
      model: { ...gateToolModel, supportsStreamUsage: false },
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: resilientGateway,
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
    });

    expect(capturedBodies[0].stream_options).toBeUndefined();
    expect(okResult.assistantMessage.reasoningContent).toBe("Check artifacts first");
    expect(okResult.assistantMessage.content).toBe("Self-corrected final answer.");
    expect(okResult.assistantMessage.toolCalls[0].status).toBe("error");

    // 401 TokenExpiredError
    const onTokenExpired = vi.fn();
    const expiredRes = await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "Test 401",
      model: gateToolModel,
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: {
        ...resilientGateway,
        streamChatCompletion: vi.fn(async () => {
          throw new TokenExpiredError("Expired token", 401);
        }),
      },
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
      onTokenExpired,
    });
    expect(expiredRes.errorKind).toBe("token_expired");
    expect(expiredRes.pausedReason).toBe("token_expired");
    expect(onTokenExpired).toHaveBeenCalledTimes(1);

    // 429 Rate Limited with Retry-After
    const rateRes = await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "Test 429",
      model: gateToolModel,
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: {
        ...resilientGateway,
        streamChatCompletion: vi.fn(async () => {
          throw new GatewayHttpError(429, "Rate limit hit", "rate_limit", { retryAfterSeconds: 18 });
        }),
      },
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
    });
    expect(rateRes.errorKind).toBe("rate_limited");
    expect(rateRes.retryAfterSeconds).toBe(18);
    expect(rateRes.errorMessage).toContain("18s");

    // 400 Context-length overflow
    const ctxRes = await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "Test 400 ctx",
      model: gateToolModel,
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: {
        ...resilientGateway,
        streamChatCompletion: vi.fn(async () => {
          throw new GatewayHttpError(400, "maximum context length exceeded", "context_length_exceeded", {
            isContextLengthError: true,
          });
        }),
      },
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
    });
    expect(ctxRes.errorKind).toBe("context_length");
    expect(ctxRes.errorMessage).toMatch(/Context window exceeded/i);
  });
});

describe("TRD §8.1 Verification Gate — 4. Deterministic /skill-name & read_skill_file Security", () => {
  it("triggers /skill-name deterministically in BOTH tool-calling and RAG-only modes and blocks traversal in read_skill_file", async () => {
    const { repo } = makeGateRepo(gateRoom, gateChat);
    const largeRubric = "SEV-1 Criteria. ".repeat(3000); // > 32 KiB to verify truncation too!

    const getCatalogSkillFile = vi.fn(async (slug: string, relPath: string) => {
      if (slug === "sre-postmortem" && relPath === "SKILL.md") {
        const text = "# SRE Postmortem Gate Body\nAlways build a UTC timeline.";
        return { text, contentType: "text/markdown", bytes: new TextEncoder().encode(text) };
      }
      if (slug === "sre-postmortem" && relPath === "references/severity-rubric.md") {
        return {
          text: largeRubric,
          contentType: "text/markdown",
          bytes: new TextEncoder().encode(largeRubric),
        };
      }
      throw new Error(`Unexpected path: ${relPath}`);
    });

    let toolTurn = 0;
    let toolModeSystemPrompt = "";
    let hitlRequested = false;

    const gateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getCatalogSkillFile,
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        toolTurn++;
        const msgs = body.messages as Array<{ role: string; content: string }>;
        if (toolTurn === 1) {
          toolModeSystemPrompt = msgs[0].content;
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    {
                      index: 0,
                      id: "call-bad-traversal",
                      type: "function",
                      function: {
                        name: "read_skill_file",
                        arguments: JSON.stringify({
                          slug: "sre-postmortem",
                          relative_path: "../secrets/.env",
                        }),
                      },
                    },
                    {
                      index: 1,
                      id: "call-valid-ref",
                      type: "function",
                      function: {
                        name: "read_skill_file",
                        arguments: JSON.stringify({
                          slug: "sre-postmortem",
                          relative_path: "references/severity-rubric.md",
                        }),
                      },
                    },
                  ],
                },
              },
            ],
          });
        } else {
          const traversalToolMsg = msgs.find((m) => m.role === "tool" && /traversal/i.test(m.content));
          expect(traversalToolMsg).toBeDefined();

          const validRefMsg = msgs.find((m) => m.role === "tool" && m.content.includes("SEV-1 Criteria"));
          expect(validRefMsg).toBeDefined();
          expect(new TextEncoder().encode(validRefMsg!.content).byteLength).toBeLessThanOrEqual(
            MAX_TOOL_OUTPUT_BYTES
          );

          onEvent({ choices: [{ delta: { content: "Postmortem drafted." } }] });
        }
      }),
    };

    // 1. Tool-calling mode
    const toolRes = await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "/sre-postmortem draft RCA for https://jira.corp.internal/sre-postmortem",
      model: gateToolModel,
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway,
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
      onApprovalRequested: async () => {
        hitlRequested = true;
        return "approved";
      },
    });

    expect(hitlRequested).toBe(false);
    expect(toolRes.triggeredSkillSlugs).toEqual(["sre-postmortem"]);
    expect(toolModeSystemPrompt).toContain("SRE Postmortem Gate Body");
    expect(toolRes.assistantMessage.toolCalls[0].status).toBe("error");
    expect(toolRes.assistantMessage.toolCalls[1].status).toBe("completed");
    expect(toolRes.assistantMessage.toolCalls[1].truncated).toBe(true);
    // Traversal path MUST never reach gateway.getCatalogSkillFile
    expect(getCatalogSkillFile).not.toHaveBeenCalledWith(
      "sre-postmortem",
      expect.stringContaining(".."),
      expect.anything()
    );

    // 2. RAG-only mode (`supportsTools: false`)
    let ragSystemPrompt = "";
    const ragRes = await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "/sre-postmortem summarize the outage",
      model: { ...gateToolModel, supportsTools: false },
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: {
        ...gateway,
        streamChatCompletion: vi.fn(async (body, onEvent) => {
          expect(body.tools).toBeUndefined();
          ragSystemPrompt = (body.messages as Array<{ role: string; content: string }>)[0].content;
          onEvent({ choices: [{ delta: { content: "RAG-only postmortem summary." } }] });
        }),
      },
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
    });

    expect(ragRes.assistantMessage.ragOnlyMode).toBe(true);
    expect(ragRes.triggeredSkillSlugs).toEqual(["sre-postmortem"]);
    expect(ragSystemPrompt).toContain("SRE Postmortem Gate Body");
  });
});

describe("TRD §8.1 Verification Gate — 5. search.provider: none Decoupling", () => {
  it("omits all enterprise search tools and never calls gateway.searchQuery while preserving local room tools and pinned doc excerpts", async () => {
    const existingPin: PinnedDoc = {
      id: "pin-legacy-1",
      roomId: gateRoom.id,
      provider: "tracehound",
      externalDocId: "jira:ENG-9912",
      title: "Qdrant Timeout Runbook",
      sourceType: "jira",
      canonicalUrl: "https://jira.corp.internal/browse/ENG-9912",
      excerptSnapshot: "Increase Qdrant HTTP pool size above 50 to stop connection exhaustion.",
      note: "Pinned prior to switching search.provider=none",
      pinnedAt: "2026-01-01T00:00:00Z",
    };

    const { repo } = makeGateRepo(gateRoom, gateChat, [existingPin]);
    const searchQuerySpy = vi.fn();
    let sentTools: string[] = [];
    let toolModeSystemPrompt = "";

    const gateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: searchQuerySpy,
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        if (Array.isArray(body.tools)) {
          sentTools = (body.tools as Array<{ function: { name: string } }>).map((t) => t.function.name);
        }
        toolModeSystemPrompt = (body.messages as Array<{ role: string; content: string }>)[0].content;
        onEvent({ choices: [{ delta: { content: "Answered from pinned runbook and local tools." } }] });
      }),
    };

    // Tool-calling mode with search.provider: none
    await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "What does our pinned runbook recommend?",
      model: gateToolModel,
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway,
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
    });

    // Enterprise search tools MUST be absent
    expect(sentTools).not.toContain("search_enterprise_knowledge");
    expect(sentTools).not.toContain("get_enterprise_document");
    expect(sentTools).not.toContain("list_enterprise_sources");
    expect(sentTools).not.toContain("ask_knowledge");

    // Local room tools MUST remain intact
    expect(sentTools).toContain("search_room_artifacts");
    expect(sentTools).toContain("read_artifact");
    expect(sentTools).toContain("write_artifact");
    expect(sentTools).toContain("load_skill");
    expect(sentTools).toContain("read_skill_file");
    expect(sentTools).toContain("run_python");

    // Existing pinned doc excerptSnapshot & canonicalUrl remain intact in context
    expect(toolModeSystemPrompt).toContain("Qdrant Timeout Runbook");
    expect(toolModeSystemPrompt).toContain("https://jira.corp.internal/browse/ENG-9912");
    expect(toolModeSystemPrompt).toContain("Increase Qdrant HTTP pool size above 50");

    // RAG-only mode with search.provider: none MUST also never call gateway.searchQuery
    await runAgentTurn({
      room: gateRoom,
      chat: gateChat,
      userPrompt: "Summarize pinned doc",
      model: { ...gateToolModel, supportsTools: false },
      catalog: gateCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway,
      searchManager: idleSearchManager,
      executor: idleExecutor,
      attachedArtifactIds: [],
    });

    expect(searchQuerySpy).not.toHaveBeenCalled();
  });
});
