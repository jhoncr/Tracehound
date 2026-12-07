/**
 * Multi-Turn Client-Side Agent Loop for AI Workbench (Local-First Edition).
 *
 * Capabilities & Guardrails (TRD §6.2 & §6.3):
 * - Streams OpenAI-compatible SSE deltas (`content`, `reasoning_content`/`reasoning`,
 *   incremental `<think>...</think>` blocks split across chunks, incremental `tool_calls`).
 * - Gates `stream_options: { include_usage: true }` strictly behind
 *   `model.supportsStreamUsage === true`, and incorporates actual `usage.prompt_tokens`
 *   into `ContextBudgetSnapshot` whenever returned by vLLM.
 * - Self-corrects malformed `delta.tool_calls` JSON arguments by returning a structured
 *   `role: "tool"` JSON error back to the LLM without crashing or passing `{}`.
 * - Deterministically resolves `/skill-name` triggers in BOTH tool-calling mode AND
 *   RAG-only fallback mode (`model.supportsTools === false`), injecting full `SKILL.md`
 *   + bundled file manifest and mounting `scripts/*.py` into `run_python`.
 * - Classifies actionable upstream errors (`token_expired`, `rate_limited` with
 *   `retryAfterSeconds`, `context_length`, `aborted`, `generic`).
 * - Supports Edit & Regenerate via `skipAppendUserMessage?: boolean`.
 * - Enforces hard `maxSteps` (default 8), duplicate call detection, 32 KiB output
 *   truncation, HITL approval persistence + `reconcileStaleApprovals`, and clean
 *   `AbortSignal` cancellation preserving partial streamed drafts.
 */

import {
  GatewayHttpError,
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
import {
  buildSkillIndexPrompt,
  extractSlashSkillTriggers,
  formatLoadedSkillBundle,
  loadFullSkillBundle,
  type LoadedSkillBundle,
} from "./skills";
import { buildAgentToolSet, truncateToolOutput } from "./tools";

export const DEFAULT_MAX_STEPS = 8;

export type AgentErrorKind =
  | "token_expired"
  | "rate_limited"
  | "context_length"
  | "aborted"
  | "generic";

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
  skipAppendUserMessage?: boolean;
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
  errorKind?: AgentErrorKind;
  retryAfterSeconds?: number;
  errorMessage?: string;
  triggeredSkillSlugs?: string[];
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

interface StreamUsageInfo {
  promptTokens?: number;
  completionTokens?: number;
  totalTokens?: number;
}

export interface ThinkTagStreamParser {
  push(chunk: string): { contentDelta: string; reasoningDelta: string };
  flush(): { contentDelta: string; reasoningDelta: string };
}

const THINK_OPEN_TAG = "<think>";
const THINK_CLOSE_TAG = "</think>";

const CONTEXT_LENGTH_PATTERNS = [
  /context_length_exceeded/i,
  /maximum context length/i,
  /context window/i,
  /too many tokens/i,
  /exceeds the maximum context/i,
  /prompt is too long/i,
  /max_model_len/i,
  /input is too long/i,
  /reduce the length of the messages/i,
];

/**
 * Stateful incremental `<think>...</think>` streaming parser for vLLM models
 * that emit inline reasoning tags inside `delta.content` (including tags split
 * arbitrarily across SSE chunks).
 */
export function createThinkTagStreamParser(): ThinkTagStreamParser {
  let inThink = false;
  let pending = "";

  return {
    push(chunk: string): { contentDelta: string; reasoningDelta: string } {
      if (!chunk) {
        return { contentDelta: "", reasoningDelta: "" };
      }

      pending += chunk;
      let contentDelta = "";
      let reasoningDelta = "";

      while (pending.length > 0) {
        const target = inThink ? THINK_CLOSE_TAG : THINK_OPEN_TAG;
        const lower = pending.toLowerCase();
        const tagIdx = lower.indexOf(target);

        if (tagIdx !== -1) {
          const before = pending.slice(0, tagIdx);
          if (before) {
            if (inThink) {
              reasoningDelta += before;
            } else {
              contentDelta += before;
            }
          }
          pending = pending.slice(tagIdx + target.length);
          inThink = !inThink;
          continue;
        }

        // Retain the longest suffix of `pending` that could be a prefix of `target`
        const maxKeep = Math.min(lower.length, target.length - 1);
        let keepLen = 0;
        for (let len = maxKeep; len >= 1; len--) {
          if (lower.endsWith(target.slice(0, len))) {
            keepLen = len;
            break;
          }
        }

        const safeEmitLen = pending.length - keepLen;
        if (safeEmitLen > 0) {
          const emit = pending.slice(0, safeEmitLen);
          if (inThink) {
            reasoningDelta += emit;
          } else {
            contentDelta += emit;
          }
          pending = pending.slice(safeEmitLen);
        }
        break;
      }

      return { contentDelta, reasoningDelta };
    },

    flush(): { contentDelta: string; reasoningDelta: string } {
      if (!pending) {
        return { contentDelta: "", reasoningDelta: "" };
      }
      const tail = pending;
      pending = "";
      return inThink
        ? { contentDelta: "", reasoningDelta: tail }
        : { contentDelta: tail, reasoningDelta: "" };
    },
  };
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

function isContextLengthOverflow(err: GatewayHttpError): boolean {
  if (err.isContextLengthError === true) {
    return true;
  }
  const combined = `${err.code ?? ""} ${err.detail ?? ""} ${err.message ?? ""}`;
  return CONTEXT_LENGTH_PATTERNS.some((pattern) => pattern.test(combined));
}

interface ClassifiedError {
  pausedReason: "token_expired" | "aborted" | "error";
  errorKind: AgentErrorKind;
  errorMessage?: string;
  retryAfterSeconds?: number;
}

function classifyTurnError(err: unknown, signal?: AbortSignal): ClassifiedError {
  if (err instanceof TokenExpiredError) {
    return {
      pausedReason: "token_expired",
      errorKind: "token_expired",
      errorMessage: err.detail || err.message,
    };
  }

  if (signal?.aborted || isAbortError(err)) {
    return {
      pausedReason: "aborted",
      errorKind: "aborted",
    };
  }

  if (err instanceof GatewayHttpError) {
    if (err.status === 429) {
      const retryAfterSeconds =
        typeof err.retryAfterSeconds === "number" &&
        Number.isFinite(err.retryAfterSeconds) &&
        err.retryAfterSeconds >= 0
          ? Math.ceil(err.retryAfterSeconds)
          : undefined;
      const baseMsg =
        retryAfterSeconds !== undefined
          ? `Rate limited — retry in ${retryAfterSeconds}s.`
          : "Rate limited — please wait a moment and retry.";
      return {
        pausedReason: "error",
        errorKind: "rate_limited",
        retryAfterSeconds,
        errorMessage: baseMsg,
      };
    }

    if (err.status === 400 && isContextLengthOverflow(err)) {
      return {
        pausedReason: "error",
        errorKind: "context_length",
        errorMessage: "Context window exceeded — trim older turns or detach an artifact.",
      };
    }

    return {
      pausedReason: "error",
      errorKind: "generic",
      errorMessage: err.detail || err.message,
    };
  }

  return {
    pausedReason: "error",
    errorKind: "generic",
    errorMessage: err instanceof Error ? err.message : String(err),
  };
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

function safeParseToolArgs(rawArgumentsJson: string):
  | {
      ok: true;
      args: Record<string, unknown>;
    }
  | {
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
  triggeredSkillsPrompt: string;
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
      "- Call `load_skill(slug)` whenever a listed room skill applies, and `read_skill_file(slug, relative_path)` to read its bundled references or templates.",
    ];
    if (opts.searchEnabled) {
      toolHints.unshift(
        "- Use `search_enterprise_knowledge`, `get_enterprise_document`, and `list_enterprise_sources` for internal enterprise knowledge."
      );
    }
    if (opts.pythonAvailable) {
      toolHints.push(
        "- Use `run_python` for data analysis, CSV/XLSX/PDF processing, and matplotlib charts (read inputs from `/workspace/inputs/`, pure-Python skill scripts from `/workspace/skills/<slug>/scripts/`, and save artifacts to `/workspace/outputs/`)."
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

  // Deterministic `/skill-name` triggers apply in BOTH tool-calling mode AND RAG-only mode
  if (opts.triggeredSkillsPrompt) {
    sections.push(opts.triggeredSkillsPrompt);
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
  usage?: StreamUsageInfo;
}> {
  let content = "";
  let reasoning = "";
  let usage: StreamUsageInfo | undefined;
  const thinkParser = createThinkTagStreamParser();
  const toolCallBuilders = new Map<
    number,
    { id: string; type: "function"; name: string; arguments: string }
  >();

  await opts.gateway.streamChatCompletion(
    opts.requestBody,
    (chunk) => {
      // Capture vLLM/OpenAI usage even on final usage-only chunks (`choices: []`)
      const rawUsage = chunk.usage as Record<string, unknown> | undefined;
      if (rawUsage && typeof rawUsage === "object") {
        const promptTokens =
          typeof rawUsage.prompt_tokens === "number" && Number.isFinite(rawUsage.prompt_tokens)
            ? rawUsage.prompt_tokens
            : undefined;
        const completionTokens =
          typeof rawUsage.completion_tokens === "number" &&
          Number.isFinite(rawUsage.completion_tokens)
            ? rawUsage.completion_tokens
            : undefined;
        const totalTokens =
          typeof rawUsage.total_tokens === "number" && Number.isFinite(rawUsage.total_tokens)
            ? rawUsage.total_tokens
            : undefined;
        if (
          promptTokens !== undefined ||
          completionTokens !== undefined ||
          totalTokens !== undefined
        ) {
          usage = { promptTokens, completionTokens, totalTokens };
        }
      }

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

      // 1. Explicit vLLM reasoning fields (`delta.reasoning_content` / `delta.reasoning`)
      const rawReasoning =
        typeof delta.reasoning_content === "string"
          ? delta.reasoning_content
          : typeof delta.reasoning === "string"
            ? delta.reasoning
            : "";
      if (rawReasoning.length > 0) {
        reasoning += rawReasoning;
        reasoningDelta += rawReasoning;
      }

      // 2. Incremental `<think>...</think>` parsing on `delta.content`
      if (typeof delta.content === "string" && delta.content.length > 0) {
        const parsed = thinkParser.push(delta.content);
        if (parsed.contentDelta.length > 0) {
          content += parsed.contentDelta;
          textDelta += parsed.contentDelta;
        }
        if (parsed.reasoningDelta.length > 0) {
          reasoning += parsed.reasoningDelta;
          reasoningDelta += parsed.reasoningDelta;
        }
      }

      // 3. Incremental `delta.tool_calls` assembly buffered by index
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

  // Flush any buffered partial `<think>` prefix at end of stream
  const flushed = thinkParser.flush();
  if (flushed.contentDelta || flushed.reasoningDelta) {
    content += flushed.contentDelta;
    reasoning += flushed.reasoningDelta;
    opts.onTextDelta(flushed.contentDelta, flushed.reasoningDelta);
  }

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

  return { content, reasoning, toolCalls, usage };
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
    skipAppendUserMessage = false,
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

  // 1. Persist user message unless regenerating an edited user turn (`skipAppendUserMessage`)
  if (!skipAppendUserMessage && userPrompt.trim().length > 0) {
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
  const [historyMessages, pinnedDocs, personalSkills, personalMcpServers] = await Promise.all([
    repo.listMessages(chat.id),
    repo.listPinnedDocs(room.id),
    repo.listPersonalSkills(),
    repo.listPersonalMcpServers(),
  ]);

  const effectiveUserPrompt =
    userPrompt.trim().length > 0
      ? userPrompt
      : ([...historyMessages].reverse().find((m) => m.role === "user")?.content ?? "");

  const preparedAttachments = await prepareAttachedArtifacts({
    roomId: room.id,
    attachedArtifactIds,
    userPrompt: effectiveUserPrompt,
    model,
    repo,
    searchManager,
  });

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
  const triggeredSkillSlugs: string[] = [];
  const loadedSkillSlugs = new Set<string>();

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

  const buildErrorResult = async (
    err: unknown,
    budget: ContextBudgetSnapshot
  ): Promise<AgentTurnResult> => {
    const classified = classifyTurnError(err, signal);
    await persistAssistant({ partial: true, errorMessage: classified.errorMessage });
    emitDraft(true);
    if (classified.errorKind === "token_expired") {
      onTokenExpired?.();
    }
    return {
      assistantMessage,
      pausedReason: classified.pausedReason,
      errorKind: classified.errorKind,
      retryAfterSeconds: classified.retryAfterSeconds,
      errorMessage: classified.errorMessage,
      triggeredSkillSlugs: [...triggeredSkillSlugs],
      budget,
    };
  };

  // Early abort check
  if (signal?.aborted) {
    const emptyBudget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
    onBudgetUpdate?.(emptyBudget);
    await persistAssistant({ partial: true });
    return {
      assistantMessage,
      pausedReason: "aborted",
      errorKind: "aborted",
      triggeredSkillSlugs: [],
      budget: emptyBudget,
    };
  }

  // 4. Deterministic `/skill-name` triggering (works in BOTH tool-calling AND RAG-only modes!)
  const triggeredBundles: LoadedSkillBundle[] = [];
  const candidateSlashSlugs = extractSlashSkillTriggers(effectiveUserPrompt);
  for (const slug of candidateSlashSlugs) {
    try {
      const bundle = await loadFullSkillBundle(slug, {
        orgSkills: catalog.skills ?? [],
        personalSkills,
        repo,
        gateway,
        signal,
      });
      if (bundle && !triggeredSkillSlugs.includes(bundle.slug)) {
        triggeredSkillSlugs.push(bundle.slug);
        loadedSkillSlugs.add(bundle.slug);
        triggeredBundles.push(bundle);
      }
    } catch (err) {
      if (err instanceof TokenExpiredError || signal?.aborted || isAbortError(err)) {
        const emptyBudget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
        return await buildErrorResult(err, emptyBudget);
      }
      // Soft-degrade if a lazy org skill file fetch fails transiently
    }
  }

  const triggeredSkillsPrompt =
    triggeredBundles.length > 0
      ? [
          "## Explicitly Invoked Skills (Deterministic `/skill-name` Trigger)",
          "The user explicitly invoked the following skill(s) for this turn. Follow their instructions closely:",
          ...triggeredBundles.map((bundle) => formatLoadedSkillBundle(bundle)),
        ].join("\n\n")
      : "";

  // 5. For RAG-only mode (non-tool-calling vLLM models), auto-retrieve enterprise + local BM25 context
  let ragContext = "";
  if (ragOnlyMode && effectiveUserPrompt.trim()) {
    const ragSections: string[] = [];

    if (searchCapabilities.enabled) {
      try {
        const searchResp = await gateway.searchQuery(
          {
            query: effectiveUserPrompt,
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
        if (err instanceof TokenExpiredError || signal?.aborted || isAbortError(err)) {
          const budget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
          return await buildErrorResult(err, budget);
        }
        // Soft-degrade on transient search error in RAG-only mode
      }
    }

    try {
      const localHits = await searchManager.searchRoom(room.id, effectiveUserPrompt, 5);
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

  // 6. Build progressive-disclosure skill index & unified tool registry
  const skillIndexPrompt = buildSkillIndexPrompt(
    catalog.skills ?? [],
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
        loadedSkillSlugs,
        onArtifactCreated,
        signal,
      });
      toolMap = toolSet.toolMap;
      openAiTools = toolSet.openAiTools;
    } catch (err) {
      const budget = computeContextBudget([], model.contextWindow, model.defaultMaxTokens);
      return await buildErrorResult(err, budget);
    }
  }

  // 7. Assemble OpenAI conversation messages
  const systemPrompt = buildBaseSystemPrompt({
    room,
    pinnedDocs,
    skillIndexPrompt,
    triggeredSkillsPrompt,
    attachmentsTextContext: preparedAttachments.textContext,
    ragOnlyMode,
    ragContext,
    pythonAvailable: executor.supportedLanguages.includes("python"),
    searchEnabled: searchCapabilities.enabled,
  });

  const llmMessages: LlmMessage[] = [{ role: "system", content: systemPrompt }];

  // Filter out the assistant placeholder message we just created
  const conversationHistory = historyMessages.filter(
    (m) => m.id !== assistantMessage.id && (m.role === "user" || m.role === "assistant")
  );

  // Find index of the latest user message so vision images attach ONLY when model.supportsVision === true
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

  // 8. Execute turn loop (1 step for RAG-only mode; up to `maxSteps` for tool-calling mode)
  const effectiveMaxSteps = ragOnlyMode ? 1 : maxSteps;

  for (let step = 0; step < effectiveMaxSteps; step++) {
    if (signal?.aborted) {
      await persistAssistant({ partial: true });
      return {
        assistantMessage,
        pausedReason: "aborted",
        errorKind: "aborted",
        triggeredSkillSlugs: [...triggeredSkillSlugs],
        budget: latestBudget,
      };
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

    // vLLM `supports_stream_usage` gating: ONLY include `stream_options` when explicitly supported!
    if (model.supportsStreamUsage === true) {
      requestBody.stream_options = { include_usage: true };
    }

    // NEVER send `tools` payload when model.supportsTools === false (ragOnlyMode)
    if (!ragOnlyMode && openAiTools.length > 0) {
      requestBody.tools = openAiTools;
      requestBody.tool_choice = "auto";
    }

    const baseContentBeforeStep = accumulatedContent;
    const baseReasoningBeforeStep = accumulatedReasoning;
    let stepText = "";
    let stepReasoning = "";

    let completion: {
      content: string;
      reasoning: string;
      toolCalls: AssembledToolCall[];
      usage?: StreamUsageInfo;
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
            stepReasoning += reasoningDelta;
            accumulatedReasoning = baseReasoningBeforeStep
              ? `${baseReasoningBeforeStep}\n\n${stepReasoning}`
              : stepReasoning;
          }
          emitDraft(true);
        },
      });
    } catch (err) {
      return await buildErrorResult(err, latestBudget);
    }

    // Re-sync accumulated content and reasoning cleanly
    if (completion.content) {
      accumulatedContent = baseContentBeforeStep
        ? `${baseContentBeforeStep}\n\n${completion.content}`
        : completion.content;
    }
    if (completion.reasoning) {
      accumulatedReasoning = baseReasoningBeforeStep
        ? `${baseReasoningBeforeStep}\n\n${completion.reasoning}`
        : completion.reasoning;
    }

    // Incorporate actual `prompt_tokens` returned by vLLM into `ContextBudgetSnapshot`
    if (
      completion.usage?.promptTokens !== undefined &&
      Number.isFinite(completion.usage.promptTokens) &&
      completion.usage.promptTokens >= 0
    ) {
      const actualPromptTokens = completion.usage.promptTokens;
      const percent =
        latestBudget.maxTokens > 0
          ? Math.min(100, Math.round((actualPromptTokens / latestBudget.maxTokens) * 100))
          : 100;
      latestBudget = {
        ...latestBudget,
        usedTokens: actualPromptTokens,
        percent,
      };
      onBudgetUpdate?.(latestBudget);
    }

    if (signal?.aborted) {
      await persistAssistant({ partial: true });
      emitDraft(true);
      return {
        assistantMessage,
        pausedReason: "aborted",
        errorKind: "aborted",
        triggeredSkillSlugs: [...triggeredSkillSlugs],
        budget: latestBudget,
      };
    }

    // If no tool calls (or RAG-only mode), we are done!
    if (ragOnlyMode || completion.toolCalls.length === 0) {
      await persistAssistant({ partial: false });
      emitDraft(false);
      return {
        assistantMessage,
        triggeredSkillSlugs: [...triggeredSkillSlugs],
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
        return {
          assistantMessage,
          pausedReason: "aborted",
          errorKind: "aborted",
          triggeredSkillSlugs: [...triggeredSkillSlugs],
          budget: latestBudget,
        };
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
        await persistAssistant({ partial: true });
        emitDraft(true);
        continue;
      }

      // Parse JSON arguments FIRST so malformed streamed tool JSON triggers self-correction
      const parsedArgs = safeParseToolArgs(tc.function.arguments);
      if (!parsedArgs.ok) {
        record.status = "error";
        record.resultPreview = parsedArgs.error;
        const structuredError = JSON.stringify({
          error: `Malformed JSON arguments for tool "${toolName}": ${parsedArgs.error}. Return valid JSON object arguments and retry.`,
          tool: toolName,
          raw_arguments: tc.function.arguments.slice(0, 1000),
        });
        llmMessages.push({
          role: "tool",
          tool_call_id: tc.id,
          content: structuredError,
        });
        await persistAssistant({ partial: true });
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
        await persistAssistant({ partial: true });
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
          return {
            assistantMessage,
            pausedReason: "aborted",
            errorKind: "aborted",
            triggeredSkillSlugs: [...triggeredSkillSlugs],
            budget: latestBudget,
          };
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
          return await buildErrorResult(err, latestBudget);
        }

        if (signal?.aborted || isAbortError(err)) {
          record.status = "cancelled";
          record.resultPreview = "Tool execution cancelled.";
          await persistAssistant({ partial: true });
          emitDraft(true);
          return {
            assistantMessage,
            pausedReason: "aborted",
            errorKind: "aborted",
            triggeredSkillSlugs: [...triggeredSkillSlugs],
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
    triggeredSkillSlugs: [...triggeredSkillSlugs],
    budget: latestBudget,
  };
}
