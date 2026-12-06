/**
 * Multi-Turn Client-Side Agent Loop for AI Workbench (Local-First Edition).
 *
 * Capabilities & Guardrails (TRD §6.2):
 * - Streams OpenAI-compatible SSE deltas (`content`, `reasoning_content`, incremental `tool_calls`).
 * - Persists user & assistant messages (including partial drafts) in `WorkspaceRepository`.
 * - Enforces hard `maxSteps` (default 8) returning `pausedReason: "max_steps"`.
 * - Duplicate identical `(tool, canonicalArgs)` loop detection with model guidance.
 * - Clean `AbortSignal` cancellation across LLM, MCP, HITL waits, and Pyodide while
 *   preserving partial streamed content (`partial: true`).
 * - Non-tool-calling fallback (`model.supportsTools === false`): degrades cleanly to
 *   RAG-only mode (`ragOnlyMode: true`), auto-injecting enterprise search (if enabled)
 *   + local room BM25 excerpts without sending a `tools` payload.
 * - HITL approval pause/resume persisting `pendingApproval` on the chat +
 *   `reconcileStaleApprovals` marking orphaned approvals from prior tab sessions as
 *   `status: "cancelled_reload"`.
 * - Catches `TokenExpiredError`, preserves partial state, calls `onTokenExpired?.()`,
 *   and returns `pausedReason: "token_expired"`.
 */

import {
  TokenExpiredError,
  type Artifact,
  type Chat,
  type Citation,
  type DeviceLocalStore,
  type DiscoveredModel,
  type ExecutionProvider,
  type GatewayCatalogResponse,
  type GatewayClientInterface,
  type Message,
  type PendingApproval,
  type PinnedDoc,
  type Room,
  type RoomSearchManagerInterface,
  type SearchCapabilitiesResponse,
  type ToolCallRecord,
  type WorkspaceRepository,
} from "../types/contracts";
import {
  computeContextBudget,
  prepareAttachedArtifacts,
  pruneMessagesToBudget,
  type BudgetMessage,
  type ContextBudgetSnapshot,
} from "./contextBudget";
import { WorkbenchMcpClient } from "./mcpClient";
import { buildSkillIndexPrompt } from "./skills";
import { buildAgentToolSet, truncateToolOutput } from "./tools";

export const DEFAULT_MAX_STEPS = 8;

export interface AgentTurnOptions {
  room: Room;
  chat: Chat;
  userPrompt: string;
  model: DiscoveredModel;
  catalog: GatewayCatalogResponse;
  searchCapabilities: SearchCapabilitiesResponse;
  repo: WorkspaceRepository;
  deviceStore: DeviceLocalStore;
  gateway: GatewayClientInterface;
  searchManager: RoomSearchManagerInterface;
  executor: ExecutionProvider;
  attachedArtifactIds: string[];
  maxSteps?: number;
  signal?: AbortSignal;
  onAssistantDraft?: (draft: Partial<Message>) => void;
  onBudgetUpdate?: (budget: ContextBudgetSnapshot) => void;
  onApprovalRequested?: (approval: PendingApproval) => Promise<"approved" | "denied">;
  onArtifactCreated?: (artifact: Artifact) => void;
  onTokenExpired?: () => void;
}

export interface AgentTurnResult {
  assistantMessage: Message;
  pausedReason?: "max_steps" | "token_expired" | "aborted" | "error";
  budget: ContextBudgetSnapshot;
}

interface AssembledToolCall {
  id: string;
  type: "function";
  function: {
    name: string;
    arguments: string;
  };
}

interface LlmMessage extends BudgetMessage {
  role: "system" | "user" | "assistant" | "tool";
  content: string | null | Array<Record<string, unknown>>;
  tool_calls?: AssembledToolCall[];
  tool_call_id?: string;
}

function generateId(prefix: string): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function isAbortError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const e = err as { name?: string; code?: string };
  return e.name === "AbortError" || e.code === "ABORT_ERR";
}

function canonicalizeValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(canonicalizeValue);
  }
  if (value && typeof value === "object") {
    const sorted: Record<string, unknown> = {};
    const record = value as Record<string, unknown>;
    for (const key of Object.keys(record).sort()) {
      sorted[key] = canonicalizeValue(record[key]);
    }
    return sorted;
  }
  return value;
}

function buildToolCallSignature(toolName: string, rawArgumentsJson: string): string {
  try {
    const parsed = rawArgumentsJson.trim() ? JSON.parse(rawArgumentsJson) : {};
    return `${toolName}::${JSON.stringify(canonicalizeValue(parsed))}`;
  } catch {
    return `${toolName}::${rawArgumentsJson.trim()}`;
  }
}

function safeParseToolArgs(rawArgumentsJson: string): {
  ok: true;
  args: Record<string, unknown>;
} | {
  ok: false;
  error: string;
} {
  const trimmed = (rawArgumentsJson ?? "").trim();
  if (!trimmed) {
    return { ok: true, args: {} };
  }
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return { ok: true, args: parsed as Record<string, unknown> };
    }
    return { ok: false, error: "Tool arguments must be a JSON object." };
  } catch (err) {
    return {
      ok: false,
      error: `Invalid JSON arguments: ${err instanceof Error ? err.message : String(err)}`,
    };
  }
}

function deduplicateCitations(existing: Citation[], incoming: Citation[]): Citation[] {
  const seen = new Set(
    existing.map(
      (c) =>
        `${c.kind}|${c.provider}|${c.externalDocId}|${c.pageNumber ?? ""}|${c.lineStart ?? ""}|${c.chunkIndex ?? ""}`
    )
  );
  const merged = [...existing];
  for (const cite of incoming) {
    const key = `${cite.kind}|${cite.provider}|${cite.externalDocId}|${cite.pageNumber ?? ""}|${cite.lineStart ?? ""}|${cite.chunkIndex ?? ""}`;
    if (!seen.has(key)) {
      seen.add(key);
      merged.push(cite);
    }
  }
  return merged;
}

function formatPinnedDocsSection(pinnedDocs: PinnedDoc[]): string {
  if (!pinnedDocs || pinnedDocs.length === 0) {
    return "";
  }
  const lines = [
    "## Pinned Room Reference Documents",
    ...pinnedDocs.map((doc, idx) => {
      const note = doc.note?.trim() ? `\n  Note: ${doc.note.trim()}` : "";
      const excerpt = doc.excerptSnapshot?.trim()
        ? `\n  Excerpt: ${doc.excerptSnapshot.trim().slice(0, 500)}`
        : "";
      return `[Pin ${idx + 1}] ${doc.title} (${doc.sourceType}, provider: ${doc.provider})\n  URL: ${doc.canonicalUrl}${note}${excerpt}`;
    }),
  ];
  return lines.join("\n");
}

function buildBaseSystemPrompt(opts: {
  room: Room;
  pinnedDocs: PinnedDoc[];
  skillIndexPrompt: string;
  attachmentsTextContext: string;
  ragOnlyMode: boolean;
  ragContext?: string;
  pythonAvailable: boolean;
  searchEnabled: boolean;
}): string {
  const sections: string[] = [
    `You are AI Workbench, an accurate enterprise engineering assistant working inside the room "${opts.room.name}".`,
    "Ground factual claims in retrieved enterprise documents, pinned references, and local room artifacts. Cite filenames with line ranges or PDF pages and canonical document URLs whenever available.",
  ];

  if (opts.ragOnlyMode) {
    sections.push(
      "Note: The active model does not support native tool calling, so this turn runs in RAG-only mode using automatically retrieved context below. Answer clearly from the provided context and mention any gaps."
    );
  } else {
    const toolHints: string[] = [
      "- Use `search_room_artifacts` / `read_artifact` to inspect local room files and `write_artifact` to create or update versioned room artifacts.",
      "- Call `load_skill(slug)` whenever a listed room skill applies to the user's task.",
    ];
    if (opts.searchEnabled) {
      toolHints.unshift(
        "- Use `search_enterprise_knowledge`, `get_enterprise_document`, and `list_enterprise_sources` for internal enterprise knowledge."
      );
    }
    if (opts.pythonAvailable) {
      toolHints.push(
        "- Use `run_python` for data analysis, CSV/XLSX/PDF processing, and matplotlib charts (read inputs from `/workspace/inputs/` and save artifacts to `/workspace/outputs/`)."
      );
    }
    sections.push(`## Tool Usage Guidelines\n${toolHints.join("\n")}`);
  }

  if (opts.room.systemInstructions?.trim()) {
    sections.push(`## Room Instructions\n${opts.room.systemInstructions.trim()}`);
  }

  const pinnedSection = formatPinnedDocsSection(opts.pinnedDocs);
  if (pinnedSection) {
    sections.push(pinnedSection);
  }

  if (!opts.ragOnlyMode && opts.skillIndexPrompt) {
    sections.push(opts.skillIndexPrompt);
  }

  if (opts.attachmentsTextContext) {
    sections.push(opts.attachmentsTextContext);
  }

  if (opts.ragContext) {
    sections.push(opts.ragContext);
  }

  return sections.join("\n\n");
}

async function waitForApprovalWithAbort(
  approval: PendingApproval,
  onApprovalRequested: ((approval: PendingApproval) => Promise<"approved" | "denied">) | undefined,
  signal?: AbortSignal
): Promise<"approved" | "denied" | "aborted"> {
  if (signal?.aborted) {
    return "aborted";
  }
  if (!onApprovalRequested) {
    // Fail-closed security: never auto-execute an unapproved tool if no approval handler is wired
    return "denied";
  }

  if (!signal) {
    return await onApprovalRequested(approval);
  }

  return await new Promise<"approved" | "denied" | "aborted">((resolve, reject) => {
    let settled = false;
    const onAbort = () => {
      if (settled) return;
      settled = true;
      resolve("aborted");
    };

    signal.addEventListener("abort", onAbort, { once: true });

    onApprovalRequested(approval).then(
      (decision) => {
        if (settled) return;
        settled = true;
        signal.removeEventListener("abort", onAbort);
        resolve(decision);
      },
      (err) => {
        if (settled) return;
        settled = true;
        signal.removeEventListener("abort", onAbort);
        reject(err);
      }
    );
  });
}

async function streamSingleCompletion(opts: {
  gateway: GatewayClientInterface;
  requestBody: Record<string, unknown>;
  signal?: AbortSignal;
  onTextDelta: (contentDelta: string, reasoningDelta: string) => void;
}): Promise<{
  content: string;
  reasoning: string;
  toolCalls: AssembledToolCall[];
}> {
  let content = "";
  let reasoning = "";
  const toolCallBuilders = new Map<
    number,
    { id: string; type: "function"; name: string; arguments: string }
  >();

  await opts.gateway.streamChatCompletion(
    opts.requestBody,
    (chunk) => {
      const choices = chunk.choices;
      if (!Array.isArray(choices) || choices.length === 0) {
        return;
      }
      const first = choices[0] as Record<string, unknown> | undefined;
      if (!first || typeof first !== "object") {
        return;
      }

      const delta = (first.delta ?? first.message) as Record<string, unknown> | undefined;
      if (!delta || typeof delta !== "object") {
        return;
      }

      let textDelta = "";
      let reasoningDelta = "";

      if (typeof delta.content === "string" && delta.content.length > 0) {
        content += delta.content;
        textDelta = delta.content;
      }

      const rawReasoning =
        typeof delta.reasoning_content === "string"
          ? delta.reasoning_content
          : typeof delta.reasoning === "string"
            ? delta.reasoning
            : "";
      if (rawReasoning.length > 0) {
        reasoning += rawReasoning;
        reasoningDelta = rawReasoning;
      }

      if (Array.isArray(delta.tool_calls)) {
        for (let i = 0; i < delta.tool_calls.length; i++) {
          const tc = delta.tool_calls[i] as Record<string, unknown> | undefined;
          if (!tc || typeof tc !== "object") continue;
          const idx = typeof tc.index === "number" ? tc.index : i;
          let builder = toolCallBuilders.get(idx);
          if (!builder) {
            builder = {
              id: typeof tc.id === "string" && tc.id ? tc.id : generateId(`call_${idx}`),
              type: "function",
              name: "",
              arguments: "",
            };
            toolCallBuilders.set(idx, builder);
          } else if (typeof tc.id === "string" && tc.id) {
            builder.id = tc.id;
          }

          const fn = tc.function as Record<string, unknown> | undefined;
          if (fn && typeof fn === "object") {
            if (typeof fn.name === "string") {
              builder.name += fn.name;
            }
            if (typeof fn.arguments === "string") {
              builder.arguments += fn.arguments;
            }
          }
        }
      }

      if (textDelta || reasoningDelta) {
        opts.onTextDelta(textDelta, reasoningDelta);
      }
    },
    opts.signal
  );

  const toolCalls: AssembledToolCall[] = Array.from(toolCallBuilders.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([, b]) => ({
      id: b.id,
      type: "function" as const,
      function: {
        name: b.name.trim(),
        arguments: b.arguments,
      },
    }))
    .filter((tc) => tc.function.name.length > 0);

  return { content, reasoning, toolCalls };
}

/**
 * Reconciles stale pending HITL approvals left behind by closed or reloaded
 * browser tabs in a room so chats never remain wedged in `pending`.
 */
export async function reconcileStaleApprovals(
  repo: WorkspaceRepository,
  roomId: string,
  currentTabSessionId: string
): Promise<number> {
  const chats = await repo.listChats(roomId);
  let reconciled = 0;

  for (const chat of chats) {
    const pending = chat.pendingApproval;
    if (
      pending &&
      pending.status === "pending" &&
      pending.tabSessionId !== currentTabSessionId
    ) {
      await repo.updateChat(chat.id, {
        pendingApproval: {
          ...pending,
          status: "cancelled_reload",
        },
      });

      // Also reconcile any pending_approval tool call record on the latest assistant message
      const messages = await repo.listMessages(chat.id);
      for (let i = messages.length - 1; i >= 0; i--) {
        const msg = messages[i];
        if (msg.role !== "assistant" || !msg.toolCalls?.length) continue;
        const hasPendingCall = msg.toolCalls.some(
          (tc) => tc.id === pending.toolCallId && tc.status === "pending_approval"
        );
        if (hasPendingCall) {
          const updatedCalls: ToolCallRecord[] = msg.toolCalls.map((tc) =>
            tc.id === pending.toolCallId && tc.status === "pending_approval"
              ? {
                  ...tc,
                  status: "cancelled",
                  resultPreview: "Cancelled (tab reloaded)",
                }
              : tc
          );
          await repo.updateMessage(msg.id, { toolCalls: updatedCalls });
          break;
        }
      }

      reconciled++;
    }
  }

  return reconciled;
}

/**
 * Executes a full multi-turn client-side agent turn (or RAG-only fallback turn
 * for non-tool-calling models), streaming updates and persisting state cleanly.
 */
export async function runAgentTurn(opts: AgentTurnOptions): Promise<AgentTurnResult> {
  const {
    room,
    chat,
    userPrompt,
    model,
    catalog,
    searchCapabilities,
    repo,
    deviceStore,
    gateway,
    searchManager,
    executor,
    attachedArtifactIds,
    signal,
    onAssistantDraft,
    onBudgetUpdate,
    onApprovalRequested,
    onArtifactCreated,
    onTokenExpired,
  } = opts;

  const maxSteps =
    typeof opts.maxSteps === "number" && opts.maxSteps >= 1
      ? Math.floor(opts.maxSteps)
      : DEFAULT_MAX_STEPS;

  const ragOnlyMode = model.supportsTools === false;

  // 1. Persist user message if prompt text is non-empty
  if (userPrompt.trim().length > 0) {
    await repo.appendMessage({
      chatId: chat.id,
      role: "user",
      content: userPrompt,
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [...attachedArtifactIds],
      producedArtifactIds: [],
    });
  }

  // 2. Load room context in parallel
  const [historyMessages, pinnedDocs, personalSkills, personalMcpServers, preparedAttachments] =
    await Promise.all([
      repo.listMessages(chat.id),
      repo.listPinnedDocs(room.id),
      repo.listPersonalSkills(),
      repo.listPersonalMcpServers(),
      prepareAttachedArtifacts({
        roomId: room.id,
        attachedArtifactIds,
        userPrompt,
        model,
        repo,
        searchManager,
      }),
    ]);

  // 3. Create persisted assistant placeholder message so partial drafts always survive
  let assistantMessage = await repo.appendMessage({
    chatId: chat.id,
    role: "assistant",
    content: "",
    model: model.id,
    ragOnlyMode,
    citations: [],
    toolCalls: [],
    attachedArtifactIds: [],
    producedArtifactIds: [],
    partial: true,
  });

  let accumulatedContent = "";
  let accumulatedReasoning = "";
  let allCitations: Citation[] = [];
  const allToolCalls: ToolCallRecord[] = [];
  const allProducedArtifactIds: string[] = [];

  const emitDraft = (partial = true) => {
    onAssistantDraft?.({
      id: assistantMessage.id,
      chatId: chat.id,
      role: "assistant",
      content: accumulatedContent,
      reasoningContent: accumulatedReasoning || undefined,
      model: model.id,
      ragOnlyMode,
      citations: [...allCitations],
      toolCalls: allToolCalls.map((tc) => ({ ...tc })),
      producedArtifactIds: [...allProducedArtifactIds],
      partial,
    });
  };

  const persistAssistant = async (patch: { partial: boolean; errorMessage?: string }) => {
    assistantMessage = await repo.updateMessage(assistantMessage.id, {
      content: accumulatedContent,
      reasoningContent: accumulatedReasoning || undefined,
      model: model.id,
      ragOnlyMode,
      citations: [...allCitations],
      toolCalls: allToolCalls.map((tc) => ({ ...tc })),
      producedArtifactIds: [...allProducedArtifactIds],
      partial: patch.partial,
      errorMessage: patch.errorMessage,
    });
    return assistantMessage;
  };

  // Early abort check
  if (signal?.aborted) {
    const emptyBudget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
    onBudgetUpdate?.(emptyBudget);
    await persistAssistant({ partial: true });
    return { assistantMessage, pausedReason: "aborted", budget: emptyBudget };
  }

  // 4. For RAG-only mode (non-tool-calling vLLM models), auto-retrieve enterprise + local BM25 context
  let ragContext = "";
  if (ragOnlyMode && userPrompt.trim()) {
    const ragSections: string[] = [];

    if (searchCapabilities.enabled) {
      try {
        const searchResp = await gateway.searchQuery(
          {
            query: userPrompt,
            source_types:
              room.defaultSearchScope.length > 0 ? room.defaultSearchScope : undefined,
            limit: 5,
            group_by_doc: true,
          },
          signal
        );
        if (searchResp.results.length > 0) {
          const entCitations: Citation[] = searchResp.results.map((hit) => ({
            id: generateId("rag-ent"),
            kind: "enterprise",
            provider: hit.provider || searchResp.provider,
            externalDocId: hit.external_doc_id,
            title: hit.title,
            canonicalUrl: hit.canonical_url,
            excerptSnapshot: (hit.snippets[0]?.text || hit.excerpt_snapshot || "").slice(0, 600),
            sourceType: hit.source_type,
            chunkIndex: hit.snippets[0]?.chunk_index,
          }));
          allCitations = deduplicateCitations(allCitations, entCitations);
          ragSections.push(
            "### Retrieved Enterprise Search Context\n" +
              searchResp.results
                .map(
                  (hit, i) =>
                    `[E${i + 1}] ${hit.title} (${hit.source_type}) — ${hit.canonical_url}\n${
                      hit.snippets[0]?.text || hit.excerpt_snapshot
                    }`
                )
                .join("\n\n")
          );
        }
      } catch (err) {
        if (err instanceof TokenExpiredError) {
          const budget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
          await persistAssistant({ partial: true, errorMessage: err.detail });
          onTokenExpired?.();
          return { assistantMessage, pausedReason: "token_expired", budget };
        }
        if (signal?.aborted || isAbortError(err)) {
          const budget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
          await persistAssistant({ partial: true });
          return { assistantMessage, pausedReason: "aborted", budget };
        }
        // Soft-degrade on transient search error in RAG-only mode
      }
    }

    try {
      const localHits = await searchManager.searchRoom(room.id, userPrompt, 5);
      if (localHits.length > 0) {
        const artCitations: Citation[] = localHits.map((hit) => ({
          id: generateId("rag-art"),
          kind: "artifact",
          provider: "local-artifact",
          externalDocId: hit.artifactId,
          title: hit.artifactName,
          canonicalUrl: "",
          excerptSnapshot: hit.excerpt.slice(0, 600),
          pageNumber: hit.pageNumber,
          lineStart: hit.lineStart,
          lineEnd: hit.lineEnd,
        }));
        allCitations = deduplicateCitations(allCitations, artCitations);
        ragSections.push(
          "### Retrieved Local Room Artifact Excerpts\n" +
            localHits
              .map((hit, i) => `[L${i + 1}] ${hit.citationLabel}\n${hit.excerpt}`)
              .join("\n\n")
        );
      }
    } catch {
      // Soft-degrade if local BM25 index unavailable
    }

    if (ragSections.length > 0) {
      ragContext = `## Auto-Retrieved Context (RAG-Only Mode)\n${ragSections.join("\n\n")}`;
    }
  }

  // 5. Build progressive-disclosure skill index & unified tool registry
  const skillIndexPrompt = buildSkillIndexPrompt(
    catalog.skills,
    personalSkills,
    room.enabledSkillIds
  );

  const mcpClient = new WorkbenchMcpClient(gateway);
  let toolMap = new Map<string, Awaited<ReturnType<typeof buildAgentToolSet>>["tools"][number]>();
  let openAiTools: Awaited<ReturnType<typeof buildAgentToolSet>>["openAiTools"] = [];

  if (!ragOnlyMode) {
    try {
      const toolSet = await buildAgentToolSet({
        room,
        chatId: chat.id,
        catalog,
        searchCapabilities,
        personalSkills,
        personalMcpServers,
        repo,
        gateway,
        searchManager,
        executor,
        mcpClient,
        attachedArtifactIds,
        onArtifactCreated,
        signal,
      });
      toolMap = toolSet.toolMap;
      openAiTools = toolSet.openAiTools;
    } catch (err) {
      if (err instanceof TokenExpiredError) {
        const budget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
        await persistAssistant({ partial: true, errorMessage: err.detail });
        onTokenExpired?.();
        return { assistantMessage, pausedReason: "token_expired", budget };
      }
      if (signal?.aborted || isAbortError(err)) {
        const budget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
        await persistAssistant({ partial: true });
        return { assistantMessage, pausedReason: "aborted", budget };
      }
      const budget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
      await persistAssistant({
        partial: true,
        errorMessage: err instanceof Error ? err.message : String(err),
      });
      return { assistantMessage, pausedReason: "error", budget };
    }
  }

  // 6. Assemble OpenAI conversation messages
  const systemPrompt = buildBaseSystemPrompt({
    room,
    pinnedDocs,
    skillIndexPrompt,
    attachmentsTextContext: preparedAttachments.textContext,
    ragOnlyMode,
    ragContext,
    pythonAvailable: executor.supportedLanguages.includes("python"),
    searchEnabled: searchCapabilities.enabled,
  });

  const llmMessages: LlmMessage[] = [{ role: "system", content: systemPrompt }];

  // Filter out the assistant placeholder message we just created (it's after historyMessages,
  // or guard by id just in case) and build clean chat history
  const conversationHistory = historyMessages.filter(
    (m) => m.id !== assistantMessage.id && (m.role === "user" || m.role === "assistant")
  );

  // Find index of the latest user message so vision images attach to it ONLY when model.supportsVision === true
  let lastUserHistIdx = -1;
  for (let i = conversationHistory.length - 1; i >= 0; i--) {
    if (conversationHistory[i].role === "user") {
      lastUserHistIdx = i;
      break;
    }
  }

  for (let i = 0; i < conversationHistory.length; i++) {
    const msg = conversationHistory[i];
    if (
      i === lastUserHistIdx &&
      model.supportsVision &&
      preparedAttachments.imageDataUris.length > 0
    ) {
      const contentParts: Array<Record<string, unknown>> = [
        { type: "text", text: msg.content },
        ...preparedAttachments.imageDataUris.map((img) => ({
          type: "image_url",
          image_url: { url: img.dataUri },
        })),
      ];
      llmMessages.push({ role: "user", content: contentParts });
    } else if (msg.content.trim().length > 0) {
      llmMessages.push({
        role: msg.role === "user" ? "user" : "assistant",
        content: msg.content,
      });
    }
  }

  // Track executed tool call signatures for duplicate-call loop detection
  const executedToolSignatures = new Set<string>();
  let latestBudget: ContextBudgetSnapshot = computeContextBudget(
    llmMessages,
    model.contextWindow,
    model.defaultMaxTokens
  );

  // 7. Execute turn loop (1 step for RAG-only mode; up to `maxSteps` for tool-calling mode)
  const effectiveMaxSteps = ragOnlyMode ? 1 : maxSteps;

  for (let step = 0; step < effectiveMaxSteps; step++) {
    if (signal?.aborted) {
      await persistAssistant({ partial: true });
      return { assistantMessage, pausedReason: "aborted", budget: latestBudget };
    }

    // Apply sliding-window context budget pruning before every LLM call
    const pruned = pruneMessagesToBudget(
      llmMessages,
      model.contextWindow,
      model.defaultMaxTokens
    );
    latestBudget = pruned.budget;
    onBudgetUpdate?.(latestBudget);

    const requestBody: Record<string, unknown> = {
      model: model.id,
      messages: pruned.messages,
      max_tokens: model.defaultMaxTokens,
      stream: true,
    };

    // NEVER send `tools` payload when model.supportsTools === false (ragOnlyMode)
    if (!ragOnlyMode && openAiTools.length > 0) {
      requestBody.tools = openAiTools;
      requestBody.tool_choice = "auto";
    }

    const baseContentBeforeStep = accumulatedContent;
    let stepText = "";

    let completion: {
      content: string;
      reasoning: string;
      toolCalls: AssembledToolCall[];
    };

    try {
      completion = await streamSingleCompletion({
        gateway,
        requestBody,
        signal,
        onTextDelta: (contentDelta, reasoningDelta) => {
          if (contentDelta) {
            stepText += contentDelta;
            accumulatedContent = baseContentBeforeStep
              ? `${baseContentBeforeStep}\n\n${stepText}`
              : stepText;
          }
          if (reasoningDelta) {
            accumulatedReasoning += reasoningDelta;
          }
          emitDraft(true);
        },
      });
    } catch (err) {
      if (err instanceof TokenExpiredError) {
        await persistAssistant({ partial: true, errorMessage: err.detail });
        onTokenExpired?.();
        return {
          assistantMessage,
          pausedReason: "token_expired",
          budget: latestBudget,
        };
      }
      if (signal?.aborted || isAbortError(err)) {
        await persistAssistant({ partial: true });
        return {
          assistantMessage,
          pausedReason: "aborted",
          budget: latestBudget,
        };
      }
      const errMsg = err instanceof Error ? err.message : String(err);
      await persistAssistant({ partial: true, errorMessage: errMsg });
      return {
        assistantMessage,
        pausedReason: "error",
        budget: latestBudget,
      };
    }

    // Re-sync accumulated content cleanly
    if (completion.content) {
      accumulatedContent = baseContentBeforeStep
        ? `${baseContentBeforeStep}\n\n${completion.content}`
        : completion.content;
    }

    if (signal?.aborted) {
      await persistAssistant({ partial: true });
      emitDraft(true);
      return { assistantMessage, pausedReason: "aborted", budget: latestBudget };
    }

    // If no tool calls (or RAG-only mode), we are done!
    if (ragOnlyMode || completion.toolCalls.length === 0) {
      await persistAssistant({ partial: false });
      emitDraft(false);
      return {
        assistantMessage,
        budget: latestBudget,
      };
    }

    // Append assistant tool_calls turn to conversation history for the next LLM step
    llmMessages.push({
      role: "assistant",
      content: completion.content || null,
      tool_calls: completion.toolCalls,
    });

    // Execute requested tool calls sequentially
    for (const tc of completion.toolCalls) {
      if (signal?.aborted) {
        await persistAssistant({ partial: true });
        return { assistantMessage, pausedReason: "aborted", budget: latestBudget };
      }

      const toolName = tc.function.name;
      const registered = toolMap.get(toolName);
      const record: ToolCallRecord = {
        id: tc.id,
        name: toolName,
        argumentsJson: tc.function.arguments,
        status: "running",
        serverName: registered?.serverName,
      };
      allToolCalls.push(record);
      emitDraft(true);

      // Unknown tool guard
      if (!registered) {
        record.status = "error";
        record.resultPreview = `Unknown or unavailable tool "${toolName}".`;
        llmMessages.push({
          role: "tool",
          tool_call_id: tc.id,
          content: `Error: Tool "${toolName}" is not available in this room. Choose from the provided tool definitions or answer directly.`,
        });
        emitDraft(true);
        continue;
      }

      // Duplicate tool-call loop detection (identical tool + canonicalized args)
      const callSignature = buildToolCallSignature(toolName, tc.function.arguments);
      if (executedToolSignatures.has(callSignature)) {
        const guidance = `Duplicate tool call blocked: "${toolName}" was already invoked with identical arguments in this turn. Reuse the earlier result already in context, change the arguments, or synthesize your final response now.`;
        record.status = "error";
        record.resultPreview = guidance;
        llmMessages.push({
          role: "tool",
          tool_call_id: tc.id,
          content: guidance,
        });
        emitDraft(true);
        continue;
      }

      // Parse JSON arguments
      const parsedArgs = safeParseToolArgs(tc.function.arguments);
      if (!parsedArgs.ok) {
        record.status = "error";
        record.resultPreview = parsedArgs.error;
        llmMessages.push({
          role: "tool",
          tool_call_id: tc.id,
          content: `Error parsing tool arguments for "${toolName}": ${parsedArgs.error}`,
        });
        emitDraft(true);
        continue;
      }

      // Human-in-the-Loop (HITL) approval gate
      if (registered.needsApproval) {
        const approval: PendingApproval = {
          id: generateId("approval"),
          toolCallId: tc.id,
          serverId: registered.serverId,
          serverName: registered.serverName,
          toolName: registered.displayToolName,
          argumentsJson: tc.function.arguments,
          kind: registered.approvalKind,
          createdAt: new Date().toISOString(),
          tabSessionId: deviceStore.getTabSessionId(),
          status: "pending",
        };

        record.status = "pending_approval";
        await persistAssistant({ partial: true });
        emitDraft(true);

        // Persist pendingApproval on the chat so page reloads can detect & reconcile it
        await repo.updateChat(chat.id, { pendingApproval: approval });

        let decision: "approved" | "denied" | "aborted";
        try {
          decision = await waitForApprovalWithAbort(approval, onApprovalRequested, signal);
        } catch {
          decision = "denied";
        }

        // Clear active pending approval from chat now that it resolved or aborted
        await repo.updateChat(chat.id, { pendingApproval: null });

        if (decision === "aborted" || signal?.aborted) {
          record.status = "cancelled";
          record.resultPreview = "Cancelled before tool approval.";
          await persistAssistant({ partial: true });
          emitDraft(true);
          return { assistantMessage, pausedReason: "aborted", budget: latestBudget };
        }

        if (decision === "denied") {
          record.status = "denied";
          record.resultPreview = "Tool execution denied by user.";
          llmMessages.push({
            role: "tool",
            tool_call_id: tc.id,
            content: `User denied execution of tool "${registered.displayToolName}". Do not retry this exact action unless the user asks; proceed with an alternative or explain what cannot be completed.`,
          });
          await persistAssistant({ partial: true });
          emitDraft(true);
          continue;
        }

        record.status = "running";
        emitDraft(true);
      }

      // Mark signature as executed before running
      executedToolSignatures.add(callSignature);

      const toolStartedAt = Date.now();
      let liveStdout = "";
      let liveStderr = "";

      try {
        const result = await registered.execute(parsedArgs.args, {
          signal,
          onStreamOutput: (chunk) => {
            if (chunk.stream === "stdout") {
              liveStdout += chunk.text;
              record.stdout = liveStdout;
            } else if (chunk.stream === "stderr") {
              liveStderr += chunk.text;
              record.stderr = liveStderr;
            }
            emitDraft(true);
          },
        });

        const truncated = truncateToolOutput(result.output);
        record.durationMs = Date.now() - toolStartedAt;
        record.status = result.isError ? "error" : "completed";
        record.truncated = result.truncated || truncated.truncated;
        record.resultPreview = truncated.text.slice(0, 400);
        if (result.stdout !== undefined) record.stdout = result.stdout;
        if (result.stderr !== undefined) record.stderr = result.stderr;
        if (result.producedArtifactIds.length > 0) {
          record.producedArtifactIds = [...result.producedArtifactIds];
          for (const artId of result.producedArtifactIds) {
            if (!allProducedArtifactIds.includes(artId)) {
              allProducedArtifactIds.push(artId);
            }
          }
        }

        if (result.citations.length > 0) {
          allCitations = deduplicateCitations(allCitations, result.citations);
        }

        llmMessages.push({
          role: "tool",
          tool_call_id: tc.id,
          content: truncated.text,
        });
      } catch (err) {
        record.durationMs = Date.now() - toolStartedAt;

        if (err instanceof TokenExpiredError) {
          record.status = "error";
          record.resultPreview = err.detail;
          await persistAssistant({ partial: true, errorMessage: err.detail });
          onTokenExpired?.();
          return {
            assistantMessage,
            pausedReason: "token_expired",
            budget: latestBudget,
          };
        }

        if (signal?.aborted || isAbortError(err)) {
          record.status = "cancelled";
          record.resultPreview = "Tool execution cancelled.";
          await persistAssistant({ partial: true });
          emitDraft(true);
          return {
            assistantMessage,
            pausedReason: "aborted",
            budget: latestBudget,
          };
        }

        const errMessage = err instanceof Error ? err.message : String(err);
        record.status = "error";
        record.resultPreview = errMessage.slice(0, 400);
        llmMessages.push({
          role: "tool",
          tool_call_id: tc.id,
          content: `Error executing "${toolName}": ${errMessage}`,
        });
      }

      await persistAssistant({ partial: true });
      emitDraft(true);
    }
  }

  // Reached maxSteps while still invoking tools -> pause cleanly with `pausedReason: "max_steps"`
  const finalBudget = pruneMessagesToBudget(
    llmMessages,
    model.contextWindow,
    model.defaultMaxTokens
  ).budget;
  latestBudget = finalBudget;
  onBudgetUpdate?.(finalBudget);
  await persistAssistant({ partial: true });
  emitDraft(true);

  return {
    assistantMessage,
    pausedReason: "max_steps",
    budget: latestBudget,
  };
}
