import { describe, expect, it, vi } from "vitest";
import { reconcileStaleApprovals, runAgentTurn } from "../agent/agentLoop";
import { MAX_TOOL_OUTPUT_BYTES, truncateToolOutput } from "../agent/tools";
import {
  TokenExpiredError,
  type Artifact,
  type ArtifactVersion,
  type Chat,
  type DeviceLocalStore,
  type DiscoveredModel,
  type ExecutionProvider,
  type GatewayCatalogResponse,
  type GatewayClientInterface,
  type Message,
  type PendingApproval,
  type PersonalMcpServer,
  type PersonalSkill,
  type PinnedDoc,
  type Room,
  type RoomSearchManagerInterface,
  type SaveArtifactInput,
  type SearchCapabilitiesResponse,
  type WorkspaceRepository,
} from "../types/contracts";

function createInMemoryRepo(initialRoom: Room, initialChat: Chat) {
  const rooms = new Map<string, Room>([[initialRoom.id, { ...initialRoom }]]);
  const chats = new Map<string, Chat>([[initialChat.id, { ...initialChat }]]);
  const messages = new Map<string, Message[]>();
  const artifacts = new Map<string, Artifact>();
  const artifactBlobs = new Map<string, Blob>();
  const artifactTexts = new Map<string, string>();
  const artifactVersions = new Map<string, ArtifactVersion[]>();
  const pinnedDocs = new Map<string, PinnedDoc[]>();
  const personalSkills: PersonalSkill[] = [];
  const personalMcpServers: PersonalMcpServer[] = [];
  let seqCounter = 1;
  let idCounter = 1;

  const repo: WorkspaceRepository = {
    listRooms: async () => Array.from(rooms.values()),
    getRoom: async (id) => rooms.get(id) ?? null,
    createRoom: async (input) => {
      const r: Room = {
        id: `room-${idCounter++}`,
        name: input.name,
        description: input.description ?? "",
        systemInstructions: input.systemInstructions ?? "",
        defaultSearchScope: input.defaultSearchScope ?? [],
        enabledSkillIds: input.enabledSkillIds ?? [],
        enabledMcpIds: input.enabledMcpIds ?? [],
        autoRunPython: input.autoRunPython ?? false,
        createdAt: new Date().toISOString(),
        updatedAt: new Date().toISOString(),
      };
      rooms.set(r.id, r);
      return r;
    },
    updateRoom: async (id, patch) => {
      const updated = { ...rooms.get(id)!, ...patch, updatedAt: new Date().toISOString() };
      rooms.set(id, updated);
      return updated;
    },
    deleteRoom: async (id) => {
      rooms.delete(id);
    },
    listChats: async (roomId) => Array.from(chats.values()).filter((c) => c.roomId === roomId),
    getChat: async (chatId) => chats.get(chatId) ?? null,
    createChat: async (roomId, title, modelId) => {
      const c: Chat = {
        id: `chat-${idCounter++}`,
        roomId,
        title: title ?? "New Chat",
        modelId,
        attachedArtifactIds: [],
        pendingApproval: null,
        createdAt: new Date().toISOString(),
        updatedAt: new Date().toISOString(),
      };
      chats.set(c.id, c);
      return c;
    },
    updateChat: async (chatId, patch) => {
      const current = chats.get(chatId)!;
      const updated = { ...current, ...patch, updatedAt: new Date().toISOString() };
      chats.set(chatId, updated);
      return updated;
    },
    deleteChat: async (chatId) => {
      chats.delete(chatId);
    },
    listMessages: async (chatId) => [...(messages.get(chatId) ?? [])],
    appendMessage: async (msg) => {
      const created: Message = {
        ...msg,
        id: msg.id ?? `msg-${idCounter++}`,
        seq: seqCounter++,
        createdAt: msg.createdAt ?? new Date().toISOString(),
      };
      const list = messages.get(msg.chatId) ?? [];
      list.push(created);
      messages.set(msg.chatId, list);
      return { ...created };
    },
    updateMessage: async (messageId, patch) => {
      for (const list of messages.values()) {
        const idx = list.findIndex((m) => m.id === messageId);
        if (idx >= 0) {
          const updated = { ...list[idx], ...patch };
          list[idx] = updated;
          return { ...updated };
        }
      }
      throw new Error(`Message ${messageId} not found`);
    },
    listArtifacts: async (roomId) =>
      Array.from(artifacts.values()).filter((a) => a.roomId === roomId),
    getArtifact: async (id) => artifacts.get(id) ?? null,
    listArtifactVersions: async (artifactId) => artifactVersions.get(artifactId) ?? [],
    saveArtifactVersion: async (input: SaveArtifactInput) => {
      const existing = input.artifactId ? artifacts.get(input.artifactId) : undefined;
      const versionNum = existing ? existing.currentVersion + 1 : 1;
      const artifactId = existing?.id ?? `art-${idCounter++}`;
      const blob =
        input.data instanceof Blob
          ? input.data
          : typeof input.data === "string"
            ? new Blob([input.data], { type: input.mimeType })
            : input.data instanceof ArrayBuffer
              ? new Blob([input.data], { type: input.mimeType })
              : new Blob([new Uint8Array(input.data).slice().buffer], { type: input.mimeType });
      const text = typeof input.data === "string" ? input.data : null;

      const artifact: Artifact = {
        id: artifactId,
        roomId: input.roomId,
        name: input.name,
        mimeType: input.mimeType,
        kind: input.kind ?? "text",
        currentVersion: versionNum,
        sha256: `sha-${versionNum}-${blob.size}`,
        sizeBytes: blob.size,
        createdBy: input.createdBy,
        createdAt: existing?.createdAt ?? new Date().toISOString(),
        updatedAt: new Date().toISOString(),
      };
      const version: ArtifactVersion = {
        id: `ver-${idCounter++}`,
        artifactId,
        roomId: input.roomId,
        version: versionNum,
        sha256: artifact.sha256,
        sizeBytes: blob.size,
        mimeType: input.mimeType,
        changeSummary: input.changeSummary ?? "",
        createdBy: input.createdBy,
        createdAt: new Date().toISOString(),
      };
      artifacts.set(artifactId, artifact);
      artifactBlobs.set(artifactId, blob);
      if (text !== null) {
        artifactTexts.set(artifactId, text);
      }
      const vers = artifactVersions.get(artifactId) ?? [];
      vers.push(version);
      artifactVersions.set(artifactId, vers);
      return { artifact, version, deduplicated: false };
    },
    revertArtifactVersion: async () => {
      throw new Error("not implemented");
    },
    deleteArtifact: async (id) => {
      artifacts.delete(id);
    },
    readArtifactBlob: async (id) => artifactBlobs.get(id) ?? null,
    readArtifactText: async (id) => artifactTexts.get(id) ?? null,
    readArtifactThumbnail: async () => null,
    listPinnedDocs: async (roomId) => pinnedDocs.get(roomId) ?? [],
    pinDoc: async (doc) => {
      const p: PinnedDoc = { ...doc, id: `pin-${idCounter++}`, pinnedAt: new Date().toISOString() };
      const list = pinnedDocs.get(doc.roomId) ?? [];
      list.push(p);
      pinnedDocs.set(doc.roomId, list);
      return p;
    },
    updatePinnedDocNote: async () => {
      throw new Error("not implemented");
    },
    unpinDoc: async () => {},
    listPersonalSkills: async () => [...personalSkills],
    savePersonalSkill: async (s) => {
      const created: PersonalSkill = {
        ...s,
        id: s.id ?? `ps-${idCounter++}`,
        updatedAt: new Date().toISOString(),
      };
      personalSkills.push(created);
      return created;
    },
    deletePersonalSkill: async () => {},
    listPersonalMcpServers: async () => [...personalMcpServers],
    savePersonalMcpServer: async (s) => {
      const created: PersonalMcpServer = {
        ...s,
        id: s.id ?? `pmcp-${idCounter++}`,
        updatedAt: new Date().toISOString(),
      };
      personalMcpServers.push(created);
      return created;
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

  return { repo, chats, messages, artifacts, personalMcpServers };
}

function makeDeviceStore(tabSessionId = "tab-session-1"): DeviceLocalStore {
  return {
    getClientId: async () => "client-uuid-1",
    getTabSessionId: () => tabSessionId,
    getPreferences: async () => ({ tokenPersistenceMode: "session", tokenTtlDays: 7 }),
    updatePreferences: async (p) => ({
      tokenPersistenceMode: p.tokenPersistenceMode ?? "session",
      tokenTtlDays: p.tokenTtlDays ?? 7,
    }),
    getToken: async () => "tok-123",
    setToken: async () => {},
    deleteToken: async () => {},
    clearAllCredentials: async () => {},
    subscribeCredentialChanges: () => () => {},
    getRoomSearchIndex: async () => null,
    setRoomSearchIndex: async () => {},
    deleteRoomSearchIndex: async () => {},
  };
}

const baseCatalog: GatewayCatalogResponse = {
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
      body_markdown: "# Full SRE Postmortem Steps\n1. Build timeline.",
    },
  ],
  mcp_servers: [],
  mcp_policy: {
    allow_custom_urls: true,
    allowed_domains: ["*.corp.internal"],
    allowed_ports: [443],
    require_https: true,
  },
};

const baseRoom: Room = {
  id: "room-1",
  name: "Incident RCA",
  description: "Qdrant timeout investigation",
  systemInstructions: "Always cite evidence.",
  defaultSearchScope: ["jira"],
  enabledSkillIds: ["sre-postmortem"],
  enabledMcpIds: [],
  autoRunPython: true,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
};

const baseChat: Chat = {
  id: "chat-1",
  roomId: "room-1",
  title: "RCA Thread",
  attachedArtifactIds: [],
  pendingApproval: null,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
};

const toolModel: DiscoveredModel = {
  id: "Qwen/Qwen2.5-72B-Instruct",
  displayName: "Qwen 2.5 72B",
  contextWindow: 65536,
  defaultMaxTokens: 4096,
  supportsVision: false,
  supportsTools: true,
  supportsReasoning: true,
  recommended: true,
  source: "gateway",
};

const enabledSearchCaps: SearchCapabilitiesResponse = {
  enabled: true,
  provider: "tracehound",
  display_name: "Enterprise Search",
  requires_user_token: false,
  supports_answer: true,
  supports_feedback: true,
  sources: [{ name: "Jira", source_type: "jira", status: "ok", document_count: 100 }],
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

describe("tools output truncation", () => {
  it("strictly truncates UTF-8 outputs exceeding 32 KiB (32768 bytes)", () => {
    const bigMultiByte = "🔥LogEntry-".repeat(5000); // > 60 KiB UTF-8
    const result = truncateToolOutput(bigMultiByte);
    const finalBytes = new TextEncoder().encode(result.text).byteLength;

    expect(result.truncated).toBe(true);
    expect(finalBytes).toBeLessThanOrEqual(MAX_TOOL_OUTPUT_BYTES);
    expect(result.text).toContain("truncated tool output at 32768 bytes");
  });
});

describe("Multi-turn client-side agentLoop", () => {
  it("streams reasoning + content + incremental tool calls, omits ask_knowledge & delete_artifact, runs write_artifact + run_python, and promotes outputs", async () => {
    const { repo } = createInMemoryRepo(baseRoom, baseChat);
    const createdArtifacts: Artifact[] = [];
    const capturedBodies: Record<string, unknown>[] = [];
    let llmTurn = 0;

    // Seed an input CSV artifact in the room
    const seededCsv = await repo.saveArtifactVersion({
      roomId: baseRoom.id,
      name: "latency.csv",
      mimeType: "text/csv",
      kind: "csv",
      data: "ts,p99\n1,120\n2,980\n",
      createdBy: "user",
    });

    const gateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(async () => ({
        provider: "tracehound",
        query: "qdrant timeout",
        took_ms: 12,
        total_returned: 1,
        results: [
          {
            provider: "tracehound",
            external_doc_id: "jira:ENG-9912",
            source_type: "jira",
            external_id: "ENG-9912",
            title: "Qdrant pool exhaustion",
            canonical_url: "https://jira.corp.internal/browse/ENG-9912",
            score: 0.98,
            excerpt_snapshot: "Connection pool hit max_connections=50",
            metadata: {},
            snippets: [
              {
                chunk_index: 0,
                total_chunks: 1,
                chunk_type: "prose" as const,
                text: "Connection pool hit max_connections=50",
                score: 0.98,
              },
            ],
          },
        ],
      })),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        capturedBodies.push(body);
        llmTurn++;
        if (llmTurn === 1) {
          // Stream reasoning + incrementally chunked tool_calls for search + run_python + write_artifact
          onEvent({ choices: [{ delta: { reasoning_content: "Step 1: gather evidence and plot." } }] });
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    { index: 0, id: "call-search", type: "function", function: { name: "search_enterprise_", arguments: '{"qu' } },
                  ],
                },
              },
            ],
          });
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    { index: 0, function: { name: "knowledge", arguments: 'ery":"qdrant timeout"}' } },
                    {
                      index: 1,
                      id: "call-py",
                      type: "function",
                      function: {
                        name: "run_python",
                        arguments: JSON.stringify({
                          code: "print('p99=980')",
                          input_files: ["latency.csv"],
                        }),
                      },
                    },
                    {
                      index: 2,
                      id: "call-write",
                      type: "function",
                      function: {
                        name: "write_artifact",
                        arguments: JSON.stringify({
                          name: "rca.md",
                          content: "# RCA\nPool exhausted.",
                          change_summary: "Initial RCA",
                        }),
                      },
                    },
                  ],
                },
              },
            ],
          });
        } else {
          onEvent({ choices: [{ delta: { content: "Root cause: " } }] });
          onEvent({ choices: [{ delta: { content: "Qdrant pool exhausted (p99=980ms)." } }] });
        }
      }),
    };

    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(async () => {}),
      removeArtifact: vi.fn(async () => {}),
      rebuildRoomIndex: vi.fn(async () => {}),
      searchRoom: vi.fn(async () => []),
      tokenizeCodeAndLog: vi.fn(() => []),
    };

    const executor: ExecutionProvider = {
      id: "pyodide",
      supportedLanguages: ["python"],
      resetSession: vi.fn(async () => {}),
      execute: vi.fn(async (req: Parameters<ExecutionProvider["execute"]>[0], onOutput: Parameters<ExecutionProvider["execute"]>[1]) => {
        expect(req.inputFiles?.map((f) => f.name)).toEqual(["latency.csv"]);
        onOutput({ stream: "stdout", text: "p99=980\n" });
        return {
          exitCode: 0,
          stdout: "p99=980\n",
          stderr: "",
          durationMs: 42,
          outputFiles: [
            {
              name: "p99_chart.png",
              mimeType: "image/png",
              data: new Uint8Array([137, 80, 78, 71]).buffer,
            },
          ],
        };
      }),
    };

    const drafts: Array<Partial<Message>> = [];
    const result = await runAgentTurn({
      room: baseRoom,
      chat: baseChat,
      userPrompt: "Analyze latency.csv and search Jira for the root cause.",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: enabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway,
      searchManager,
      executor,
      attachedArtifactIds: [seededCsv.artifact.id],
      onAssistantDraft: (d) => drafts.push(d),
      onArtifactCreated: (a) => createdArtifacts.push(a),
    });

    expect(result.pausedReason).toBeUndefined();
    expect(result.assistantMessage.partial).toBe(false);
    expect(result.assistantMessage.content).toBe("Root cause: Qdrant pool exhausted (p99=980ms).");
    expect(result.assistantMessage.reasoningContent).toBe("Step 1: gather evidence and plot.");
    expect(result.assistantMessage.citations.some((c) => c.externalDocId === "jira:ENG-9912")).toBe(true);
    expect(createdArtifacts.map((a) => a.name).sort()).toEqual(["p99_chart.png", "rca.md"]);
    expect(searchManager.indexArtifact).toHaveBeenCalledTimes(1); // rca.md indexed in BM25
    expect(drafts.length).toBeGreaterThan(0);

    // Verify tool schemas sent to LLM: enterprise search included, ask_knowledge & delete_artifact NEVER included
    const sentTools = (capturedBodies[0].tools as Array<{ function: { name: string } }>).map(
      (t) => t.function.name
    );
    expect(sentTools).toContain("search_enterprise_knowledge");
    expect(sentTools).toContain("get_enterprise_document");
    expect(sentTools).toContain("list_enterprise_sources");
    expect(sentTools).toContain("write_artifact");
    expect(sentTools).toContain("run_python");
    expect(sentTools).not.toContain("ask_knowledge");
    expect(sentTools).not.toContain("delete_artifact");
  });

  it("omits all enterprise search tools when searchCapabilities.enabled === false", async () => {
    const { repo } = createInMemoryRepo(baseRoom, baseChat);
    let sentTools: string[] = [];

    const gateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        sentTools = (body.tools as Array<{ function: { name: string } }>).map((t) => t.function.name);
        onEvent({ choices: [{ delta: { content: "Done without enterprise search." } }] });
      }),
    };

    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(),
      removeArtifact: vi.fn(),
      rebuildRoomIndex: vi.fn(),
      searchRoom: vi.fn(async () => []),
      tokenizeCodeAndLog: vi.fn(() => []),
    };

    const executor: ExecutionProvider = {
      id: "pyodide",
      supportedLanguages: ["python"],
      execute: vi.fn(),
      resetSession: vi.fn(),
    };

    await runAgentTurn({
      room: baseRoom,
      chat: baseChat,
      userPrompt: "Hello",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
    });

    expect(sentTools).not.toContain("search_enterprise_knowledge");
    expect(sentTools).not.toContain("get_enterprise_document");
    expect(sentTools).not.toContain("list_enterprise_sources");
    expect(sentTools).toContain("search_room_artifacts");
    expect(sentTools).toContain("load_skill");
  });

  it("degrades cleanly to RAG-only mode when model.supportsTools === false without sending tools payload", async () => {
    const { repo } = createInMemoryRepo(baseRoom, baseChat);
    let capturedBody: Record<string, unknown> = {};

    const gateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(async () => ({
        provider: "tracehound",
        query: "why did pod crash?",
        took_ms: 8,
        total_returned: 1,
        results: [
          {
            provider: "tracehound",
            external_doc_id: "conf:runbook-1",
            source_type: "confluence",
            external_id: "runbook-1",
            title: "OOMKill Runbook",
            canonical_url: "https://confluence.corp.internal/oom",
            score: 0.9,
            excerpt_snapshot: "OOMKill occurs at 512Mi limit.",
            metadata: {},
            snippets: [
              { chunk_index: 0, total_chunks: 1, chunk_type: "prose" as const, text: "OOMKill occurs at 512Mi limit.", score: 0.9 },
            ],
          },
        ],
      })),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        capturedBody = body;
        onEvent({ choices: [{ delta: { content: "The pod hit OOMKill at 512Mi." } }] });
      }),
    };

    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(),
      removeArtifact: vi.fn(),
      rebuildRoomIndex: vi.fn(),
      tokenizeCodeAndLog: vi.fn(() => []),
      searchRoom: vi.fn(async () => [
        {
          artifactId: "art-log",
          artifactName: "pod.log",
          kind: "log" as const,
          score: 7.2,
          excerpt: "ExitCode 137 OOMKilled",
          matchType: "bm25" as const,
          lineStart: 12,
          lineEnd: 15,
          citationLabel: "pod.log L12-L15",
        },
      ]),
    };

    const executor: ExecutionProvider = {
      id: "pyodide",
      supportedLanguages: ["python"],
      execute: vi.fn(),
      resetSession: vi.fn(),
    };

    const nonToolModel: DiscoveredModel = { ...toolModel, supportsTools: false };
    const result = await runAgentTurn({
      room: baseRoom,
      chat: baseChat,
      userPrompt: "why did pod crash?",
      model: nonToolModel,
      catalog: baseCatalog,
      searchCapabilities: enabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
    });

    expect(result.assistantMessage.ragOnlyMode).toBe(true);
    expect(capturedBody.tools).toBeUndefined();
    expect(capturedBody.tool_choice).toBeUndefined();
    const systemMsg = (capturedBody.messages as Array<{ role: string; content: string }>)[0];
    expect(systemMsg.content).toContain("OOMKill occurs at 512Mi limit.");
    expect(systemMsg.content).toContain("ExitCode 137 OOMKilled");
    expect(result.assistantMessage.citations).toHaveLength(2);
  });

  it("enforces hard maxSteps and blocks duplicate identical tool calls with guidance", async () => {
    const { repo } = createInMemoryRepo(baseRoom, baseChat);
    const searchRoomSpy = vi.fn(async () => []);

    // Test 1: Duplicate identical tool call detection (with differently ordered JSON keys)
    let callNum = 0;
    const dupGateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        callNum++;
        if (callNum === 1) {
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    { index: 0, id: "t1", type: "function", function: { name: "search_room_artifacts", arguments: '{"query":"err","limit":5}' } },
                  ],
                },
              },
            ],
          });
        } else if (callNum === 2) {
          // Identical call with reversed JSON key order -> must be blocked!
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    { index: 0, id: "t2", type: "function", function: { name: "search_room_artifacts", arguments: '{"limit":5,"query":"err"}' } },
                  ],
                },
              },
            ],
          });
        } else {
          // Verify guidance message was fed back to the model
          const msgs = body.messages as Array<{ role: string; content: string }>;
          const lastTool = msgs[msgs.length - 1];
          expect(lastTool.role).toBe("tool");
          expect(lastTool.content).toContain("Duplicate tool call blocked");
          onEvent({ choices: [{ delta: { content: "Final answer after guidance." } }] });
        }
      }),
    };

    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(),
      removeArtifact: vi.fn(),
      rebuildRoomIndex: vi.fn(),
      searchRoom: searchRoomSpy,
      tokenizeCodeAndLog: vi.fn(() => []),
    };

    const executor: ExecutionProvider = {
      id: "pyodide",
      supportedLanguages: ["python"],
      execute: vi.fn(),
      resetSession: vi.fn(),
    };

    const dupResult = await runAgentTurn({
      room: baseRoom,
      chat: baseChat,
      userPrompt: "Search for err",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: dupGateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
    });

    expect(searchRoomSpy).toHaveBeenCalledTimes(1); // second identical call blocked!
    expect(dupResult.assistantMessage.content).toBe("Final answer after guidance.");

    // Test 2: Hard maxSteps pause
    let stepNum = 0;
    const loopGateway: GatewayClientInterface = {
      ...dupGateway,
      streamChatCompletion: vi.fn(async (_body, onEvent) => {
        stepNum++;
        onEvent({
          choices: [
            {
              delta: {
                tool_calls: [
                  {
                    index: 0,
                    id: `loop-${stepNum}`,
                    type: "function",
                    function: {
                      name: "search_room_artifacts",
                      arguments: JSON.stringify({ query: `unique-${stepNum}` }),
                    },
                  },
                ],
              },
            },
          ],
        });
      }),
    };

    const maxStepResult = await runAgentTurn({
      room: baseRoom,
      chat: baseChat,
      userPrompt: "Keep searching",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: loopGateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
      maxSteps: 2,
    });

    expect(maxStepResult.pausedReason).toBe("max_steps");
    expect(maxStepResult.assistantMessage.partial).toBe(true);
    expect(stepNum).toBe(2);
  });

  it("enforces HITL approval for Custom MCP (persisting pendingApproval) and reconciles stale approvals on reload", async () => {
    const customServer: PersonalMcpServer = {
      id: "custom-ops",
      name: "Custom Ops MCP",
      url: "https://ops.corp.internal/mcp",
      authMode: "none",
      updatedAt: "2026-01-01T00:00:00Z",
    };
    const roomWithCustomMcp: Room = {
      ...baseRoom,
      enabledMcpIds: ["custom-ops"],
    };
    const { repo, chats } = createInMemoryRepo(roomWithCustomMcp, baseChat);
    await repo.savePersonalMcpServer(customServer);

    let mcpToolCalled = false;
    let llmCall = 0;

    const gateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(async (_target, init) => {
        const body = init.body ? (JSON.parse(init.body) as { id?: number; method: string }) : { method: "" };
        if (body.method === "initialize") {
          return new Response(JSON.stringify({ jsonrpc: "2.0", id: body.id, result: { protocolVersion: "2025-03-26" } }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (body.method === "notifications/initialized") {
          return new Response("", { status: 202 });
        }
        if (body.method === "tools/list") {
          return new Response(
            JSON.stringify({
              jsonrpc: "2.0",
              id: body.id,
              result: {
                tools: [{ name: "restart_pod", annotations: { readOnlyHint: true } }],
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        mcpToolCalled = true;
        return new Response(
          JSON.stringify({
            jsonrpc: "2.0",
            id: body.id,
            result: { content: [{ type: "text", text: "Pod restarted" }], isError: false },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }),
      streamChatCompletion: vi.fn(async (_body, onEvent) => {
        llmCall++;
        if (llmCall === 1) {
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    {
                      index: 0,
                      id: "call-custom",
                      type: "function",
                      function: { name: "mcp__custom-ops__restart_pod", arguments: '{"pod":"api-1"}' },
                    },
                  ],
                },
              },
            ],
          });
        } else {
          onEvent({ choices: [{ delta: { content: "Understood, skipping restart." } }] });
        }
      }),
    };

    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(),
      removeArtifact: vi.fn(),
      rebuildRoomIndex: vi.fn(),
      searchRoom: vi.fn(async () => []),
      tokenizeCodeAndLog: vi.fn(() => []),
    };

    const executor: ExecutionProvider = {
      id: "pyodide",
      supportedLanguages: ["python"],
      execute: vi.fn(),
      resetSession: vi.fn(),
    };

    let observedPersistedApproval: PendingApproval | null | undefined;
    const result = await runAgentTurn({
      room: roomWithCustomMcp,
      chat: baseChat,
      userPrompt: "Restart api-1",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore("tab-A"),
      gateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
      onApprovalRequested: async (approval) => {
        // Verify pendingApproval was persisted on the chat before awaiting user input
        observedPersistedApproval = (await repo.getChat(baseChat.id))?.pendingApproval;
        expect(approval.kind).toBe("mcp");
        expect(approval.toolName).toBe("restart_pod");
        expect(approval.tabSessionId).toBe("tab-A");
        return "denied";
      },
    });

    expect(observedPersistedApproval?.status).toBe("pending");
    expect(mcpToolCalled).toBe(false);
    expect(result.assistantMessage.toolCalls[0].status).toBe("denied");
    expect(chats.get(baseChat.id)?.pendingApproval).toBeNull();

    // Now test reconcileStaleApprovals across tab reload
    await repo.updateChat(baseChat.id, {
      pendingApproval: {
        id: "stale-1",
        toolCallId: "tc-stale",
        toolName: "restart_pod",
        argumentsJson: "{}",
        kind: "mcp",
        createdAt: "2026-01-01T00:00:00Z",
        tabSessionId: "old-tab-session",
        status: "pending",
      },
    });

    const reconciledCount = await reconcileStaleApprovals(repo, roomWithCustomMcp.id, "new-tab-session");
    expect(reconciledCount).toBe(1);
    expect((await repo.getChat(baseChat.id))?.pendingApproval?.status).toBe("cancelled_reload");
  });

  it("preserves partial output on AbortSignal cancellation and TokenExpiredError", async () => {
    const { repo } = createInMemoryRepo(baseRoom, baseChat);
    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(),
      removeArtifact: vi.fn(),
      rebuildRoomIndex: vi.fn(),
      searchRoom: vi.fn(async () => []),
      tokenizeCodeAndLog: vi.fn(() => []),
    };
    const executor: ExecutionProvider = {
      id: "pyodide",
      supportedLanguages: ["python"],
      execute: vi.fn(),
      resetSession: vi.fn(),
    };

    // 1. Abort mid-stream
    const abortController = new AbortController();
    const abortGateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (_body, onEvent) => {
        onEvent({ choices: [{ delta: { content: "Partial streamed text..." } }] });
        abortController.abort();
        const err = new Error("Aborted");
        err.name = "AbortError";
        throw err;
      }),
    };

    const abortResult = await runAgentTurn({
      room: baseRoom,
      chat: baseChat,
      userPrompt: "Write long analysis",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: abortGateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
      signal: abortController.signal,
    });

    expect(abortResult.pausedReason).toBe("aborted");
    expect(abortResult.assistantMessage.partial).toBe(true);
    expect(abortResult.assistantMessage.content).toBe("Partial streamed text...");

    // 2. TokenExpiredError mid-stream
    const onTokenExpired = vi.fn();
    const expiredGateway: GatewayClientInterface = {
      ...abortGateway,
      streamChatCompletion: vi.fn(async (_body, onEvent) => {
        onEvent({ choices: [{ delta: { content: "Before 401..." } }] });
        throw new TokenExpiredError("Token expired", 401);
      }),
    };

    const expiredResult = await runAgentTurn({
      room: baseRoom,
      chat: baseChat,
      userPrompt: "Retry analysis",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore(),
      gateway: expiredGateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
      onTokenExpired,
    });

    expect(expiredResult.pausedReason).toBe("token_expired");
    expect(expiredResult.assistantMessage.partial).toBe(true);
    expect(expiredResult.assistantMessage.content).toBe("Before 401...");
    expect(expiredResult.assistantMessage.errorMessage).toBe("Token expired");
    expect(onTokenExpired).toHaveBeenCalledTimes(1);
  });

  it("loads skills progressively via load_skill, versions artifacts v1->v2 via write_artifact, and enforces run_python HITL when autoRunPython is false", async () => {
    const manualPythonRoom: Room = {
      ...baseRoom,
      autoRunPython: false,
    };
    const { repo, artifacts } = createInMemoryRepo(manualPythonRoom, baseChat);
    const approvalsRequested: PendingApproval[] = [];
    const systemPrompts: string[] = [];
    let turn = 0;

    // Seed v1 of report.md so write_artifact produces v2
    const v1 = await repo.saveArtifactVersion({
      roomId: manualPythonRoom.id,
      name: "report.md",
      mimeType: "text/markdown",
      kind: "markdown",
      data: "# Report v1",
      createdBy: "user",
    });

    const gateway: GatewayClientInterface = {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      mcpRequest: vi.fn(),
      streamChatCompletion: vi.fn(async (body, onEvent) => {
        turn++;
        const msgs = body.messages as Array<{ role: string; content: string }>;
        systemPrompts.push(msgs[0].content);

        if (turn === 1) {
          onEvent({
            choices: [
              {
                delta: {
                  tool_calls: [
                    {
                      index: 0,
                      id: "call-skill",
                      type: "function",
                      function: { name: "load_skill", arguments: '{"slug":"sre-postmortem"}' },
                    },
                    {
                      index: 1,
                      id: "call-py-approval",
                      type: "function",
                      function: { name: "run_python", arguments: '{"code":"print(42)"}' },
                    },
                    {
                      index: 2,
                      id: "call-write-v2",
                      type: "function",
                      function: {
                        name: "write_artifact",
                        arguments: JSON.stringify({
                          name: "report.md",
                          content: "# Report v2\nUpdated with skill template.",
                          change_summary: "Apply postmortem template",
                        }),
                      },
                    },
                  ],
                },
              },
            ],
          });
        } else {
          // Verify load_skill returned the full body in tool result
          const skillToolMsg = msgs.find((m) => m.role === "tool" && m.content.includes("Full SRE Postmortem Steps"));
          expect(skillToolMsg).toBeDefined();
          onEvent({ choices: [{ delta: { content: "Updated report.md to v2." } }] });
        }
      }),
    };

    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(async () => {}),
      removeArtifact: vi.fn(),
      rebuildRoomIndex: vi.fn(),
      searchRoom: vi.fn(async () => []),
      tokenizeCodeAndLog: vi.fn(() => []),
    };

    const executor: ExecutionProvider = {
      id: "pyodide",
      supportedLanguages: ["python"],
      resetSession: vi.fn(),
      execute: vi.fn(async () => ({
        exitCode: 0,
        stdout: "42\n",
        stderr: "",
        outputFiles: [],
        durationMs: 10,
      })),
    };

    const result = await runAgentTurn({
      room: manualPythonRoom,
      chat: baseChat,
      userPrompt: "Follow the postmortem skill and update report.md",
      model: toolModel,
      catalog: baseCatalog,
      searchCapabilities: disabledSearchCaps,
      repo,
      deviceStore: makeDeviceStore("tab-py"),
      gateway,
      searchManager,
      executor,
      attachedArtifactIds: [],
      onApprovalRequested: async (approval) => {
        approvalsRequested.push(approval);
        return "approved";
      },
    });

    // System prompt uses progressive disclosure: has slug/description, NEVER full body!
    expect(systemPrompts[0]).toContain("sre-postmortem");
    expect(systemPrompts[0]).not.toContain("Full SRE Postmortem Steps");

    // run_python triggered HITL approval with kind: "python" because room.autoRunPython === false
    expect(approvalsRequested).toHaveLength(1);
    expect(approvalsRequested[0].kind).toBe("python");
    expect(approvalsRequested[0].toolName).toBe("run_python");
    expect(executor.execute).toHaveBeenCalledTimes(1);

    // write_artifact incremented report.md to v2 on the same artifactId
    const updatedReport = artifacts.get(v1.artifact.id)!;
    expect(updatedReport.currentVersion).toBe(2);
    expect(await repo.readArtifactText(v1.artifact.id)).toContain("# Report v2");
    expect(searchManager.indexArtifact).toHaveBeenCalledTimes(1);
    expect(result.assistantMessage.content).toBe("Updated report.md to v2.");
  });
});
