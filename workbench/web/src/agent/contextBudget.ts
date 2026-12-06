/**
 * Context Budget Manager & Attached Artifact Preparer for On-Prem vLLM.
 *
 * Strategy (TRD §6.2):
 * - Deterministic token estimator for prompt budget tracking (`ContextBudgetSnapshot`).
 * - Sliding-window budget pruner that prunes older large tool outputs FIRST before
 *   dropping earlier conversation turns (and drops assistant+tool_calls+tool groups
 *   atomically so vLLM never receives orphaned `role: "tool"` messages).
 * - Attached artifact preparation: full text when within budget, local BM25 excerpts
 *   when large, and vision image data URIs ONLY when `model.supportsVision === true`.
 */

import type {
  DiscoveredModel,
  RoomSearchManagerInterface,
  WorkspaceRepository,
} from "../types/contracts";

export interface ContextBudgetSnapshot {
  usedTokens: number;
  maxTokens: number;
  percent: number;
  prunedToolOutputs: number;
  droppedMessages: number;
}

export interface BudgetMessage {
  role: string;
  content: unknown;
  tool_calls?: unknown;
  tool_call_id?: string;
  name?: string;
}

export interface PreparedImageAttachment {
  artifactId: string;
  name: string;
  mimeType: string;
  dataUri: string;
}

export interface PreparedAttachments {
  textContext: string;
  imageDataUris: PreparedImageAttachment[];
  includedArtifactIds: string[];
  skippedNonVisionImages: string[];
}

const CHARS_PER_TOKEN = 4;
const MESSAGE_FRAMING_TOKENS = 4;
const VISION_IMAGE_TOKEN_ESTIMATE = 1024;
const PRUNE_TOOL_THRESHOLD_CHARS = 400;
const PRUNE_TOOL_PREVIEW_CHARS = 200;
const MAX_VISION_IMAGE_BYTES = 10 * 1024 * 1024; // 10 MB safety cap for inline data URI

/**
 * Estimates token count for a string (~4 chars/token heuristic for on-prem vLLM models).
 */
export function estimateTokens(text: string): number {
  if (!text) return 0;
  return Math.ceil(text.length / CHARS_PER_TOKEN);
}

/**
 * Estimates total token cost of a chat completion message, including multimodal
 * content arrays and `tool_calls` payloads.
 */
export function estimateMessageTokens(message: BudgetMessage): number {
  let tokens = MESSAGE_FRAMING_TOKENS;

  if (typeof message.content === "string") {
    tokens += estimateTokens(message.content);
  } else if (Array.isArray(message.content)) {
    for (const part of message.content) {
      if (!part || typeof part !== "object") continue;
      const record = part as Record<string, unknown>;
      if (record.type === "text" && typeof record.text === "string") {
        tokens += estimateTokens(record.text);
      } else if (record.type === "image_url") {
        tokens += VISION_IMAGE_TOKEN_ESTIMATE;
      } else {
        tokens += estimateTokens(JSON.stringify(record));
      }
    }
  } else if (message.content !== null && message.content !== undefined) {
    tokens += estimateTokens(JSON.stringify(message.content));
  }

  if (message.tool_calls !== undefined && message.tool_calls !== null) {
    tokens += estimateTokens(JSON.stringify(message.tool_calls));
  }

  return tokens;
}

function resolvePromptTokenLimit(maxContextTokens: number, maxOutputTokens: number): number {
  const safeContext = Math.max(512, Math.floor(maxContextTokens || 32768));
  const safeOutput = Math.max(0, Math.floor(maxOutputTokens || 0));
  const remaining = safeContext - safeOutput;
  if (remaining >= 256) {
    return remaining;
  }
  return Math.max(256, Math.floor(safeContext * 0.75));
}

function computePercent(usedTokens: number, maxTokens: number): number {
  if (maxTokens <= 0) return 100;
  return Math.min(100, Math.round((usedTokens / maxTokens) * 100));
}

/**
 * Computes a point-in-time `ContextBudgetSnapshot` for a list of chat messages.
 */
export function computeContextBudget(
  messages: Array<{ role: string; content: unknown; tool_calls?: unknown }>,
  maxContextTokens: number,
  maxOutputTokens: number
): ContextBudgetSnapshot {
  const maxTokens = resolvePromptTokenLimit(maxContextTokens, maxOutputTokens);
  let usedTokens = 0;
  for (const msg of messages) {
    usedTokens += estimateMessageTokens(msg);
  }
  return {
    usedTokens,
    maxTokens,
    percent: computePercent(usedTokens, maxTokens),
    prunedToolOutputs: 0,
    droppedMessages: 0,
  };
}

function pruneToolContentString(content: string): string {
  const preview = content.slice(0, PRUNE_TOOL_PREVIEW_CHARS).trimEnd();
  return `${preview}\n... [pruned older tool output (${content.length} chars) to stay within context budget]`;
}

/**
 * Prunes messages to stay within `maxContextTokens - maxOutputTokens`:
 * 1. Prunes older large `role: "tool"` outputs FIRST before dropping any turns.
 * 2. Only if still over budget, drops oldest non-system conversation turns
 *    (keeping system prompt and the active tail turn, and dropping assistant
 *    tool_calls + their tool responses atomically).
 */
export function pruneMessagesToBudget<T extends BudgetMessage>(
  messages: T[],
  maxContextTokens: number,
  maxOutputTokens: number
): { messages: T[]; budget: ContextBudgetSnapshot } {
  const maxTokens = resolvePromptTokenLimit(maxContextTokens, maxOutputTokens);
  const working: T[] = messages.map((m) => ({ ...m }));

  let prunedToolOutputs = 0;
  let droppedMessages = 0;

  const totalTokens = () =>
    working.reduce((sum, msg) => sum + estimateMessageTokens(msg), 0);

  // Pass 1a: Prune older large tool outputs (all except the most recent tool output first)
  if (totalTokens() > maxTokens) {
    let lastToolIdx = -1;
    for (let i = working.length - 1; i >= 0; i--) {
      if (working[i].role === "tool") {
        lastToolIdx = i;
        break;
      }
    }

    for (let i = 0; i < working.length && totalTokens() > maxTokens; i++) {
      if (i === lastToolIdx) continue;
      const msg = working[i];
      if (
        msg.role === "tool" &&
        typeof msg.content === "string" &&
        msg.content.length > PRUNE_TOOL_THRESHOLD_CHARS
      ) {
        working[i] = { ...msg, content: pruneToolContentString(msg.content) };
        prunedToolOutputs++;
      }
    }

    // Pass 1b: If still over budget, prune even the newest large tool output before dropping turns
    if (totalTokens() > maxTokens && lastToolIdx >= 0) {
      const latestTool = working[lastToolIdx];
      if (
        typeof latestTool.content === "string" &&
        latestTool.content.length > PRUNE_TOOL_THRESHOLD_CHARS
      ) {
        working[lastToolIdx] = {
          ...latestTool,
          content: pruneToolContentString(latestTool.content),
        };
        prunedToolOutputs++;
      }
    }
  }

  // Pass 2: Drop oldest non-system turns only if pruning tool outputs was not enough
  while (totalTokens() > maxTokens) {
    // Preserve leading system messages
    let firstDroppableIdx = 0;
    while (firstDroppableIdx < working.length && working[firstDroppableIdx].role === "system") {
      firstDroppableIdx++;
    }

    // Preserve the latest user message (and everything after it, e.g. active tool loop)
    let lastUserIdx = -1;
    for (let i = working.length - 1; i >= firstDroppableIdx; i--) {
      if (working[i].role === "user") {
        lastUserIdx = i;
        break;
      }
    }

    // If there are no messages strictly before the latest user message, stop dropping
    const protectedStartIdx = lastUserIdx > firstDroppableIdx ? lastUserIdx : working.length - 1;
    if (firstDroppableIdx >= protectedStartIdx) {
      break;
    }

    // Determine atomic group size starting at firstDroppableIdx:
    // If dropping an assistant message with tool_calls, drop its following tool messages together.
    let dropCount = 1;
    const candidate = working[firstDroppableIdx];
    const hasToolCalls =
      candidate.role === "assistant" &&
      Array.isArray(candidate.tool_calls) &&
      candidate.tool_calls.length > 0;
    if (hasToolCalls) {
      while (
        firstDroppableIdx + dropCount < protectedStartIdx &&
        working[firstDroppableIdx + dropCount].role === "tool"
      ) {
        dropCount++;
      }
    }

    working.splice(firstDroppableIdx, dropCount);
    droppedMessages += dropCount;
  }

  const usedTokens = totalTokens();
  return {
    messages: working,
    budget: {
      usedTokens,
      maxTokens,
      percent: computePercent(usedTokens, maxTokens),
      prunedToolOutputs,
      droppedMessages,
    },
  };
}

async function readBlobAsArrayBuffer(blob: Blob): Promise<ArrayBuffer> {
  if (typeof blob.arrayBuffer === "function") {
    return await blob.arrayBuffer();
  }
  return await new Promise<ArrayBuffer>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error ?? new Error("Failed to read Blob as ArrayBuffer."));
    reader.readAsArrayBuffer(blob);
  });
}

async function blobToBase64(blob: Blob): Promise<string> {
  const buffer = await readBlobAsArrayBuffer(blob);
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  let binary = "";
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

/**
 * Prepares attached room artifacts for prompt injection:
 * - Full text if within token budget.
 * - Local BM25 excerpts (with line/page citations) if the artifact is large.
 * - Vision image data URIs ONLY when `model.supportsVision === true`.
 */
export async function prepareAttachedArtifacts(opts: {
  roomId: string;
  attachedArtifactIds: string[];
  userPrompt: string;
  model: DiscoveredModel;
  repo: WorkspaceRepository;
  searchManager: RoomSearchManagerInterface;
  maxAttachmentTokens?: number;
}): Promise<PreparedAttachments> {
  const { roomId, attachedArtifactIds, userPrompt, model, repo, searchManager } = opts;

  if (!attachedArtifactIds || attachedArtifactIds.length === 0) {
    return {
      textContext: "",
      imageDataUris: [],
      includedArtifactIds: [],
      skippedNonVisionImages: [],
    };
  }

  const promptLimit = resolvePromptTokenLimit(model.contextWindow, model.defaultMaxTokens);
  const totalAttachmentBudget =
    opts.maxAttachmentTokens ?? Math.max(1500, Math.min(16000, Math.floor(promptLimit * 0.35)));
  let remainingTokens = totalAttachmentBudget;

  const textSections: string[] = [];
  const imageDataUris: PreparedImageAttachment[] = [];
  const includedArtifactIds: string[] = [];
  const skippedNonVisionImages: string[] = [];

  const uniqueIds = Array.from(new Set(attachedArtifactIds.filter(Boolean)));

  for (const artifactId of uniqueIds) {
    const artifact = await repo.getArtifact(artifactId);
    if (!artifact || artifact.roomId !== roomId) {
      continue;
    }

    if (artifact.kind === "image") {
      if (!model.supportsVision) {
        skippedNonVisionImages.push(artifact.name);
        textSections.push(
          `### Attached Image: ${artifact.name}\n(Omitted from prompt because "${model.displayName}" does not support vision inputs.)`
        );
        continue;
      }

      const blob = await repo.readArtifactBlob(artifact.id);
      if (!blob) {
        continue;
      }
      if (blob.size > MAX_VISION_IMAGE_BYTES) {
        textSections.push(
          `### Attached Image: ${artifact.name}\n(Omitted because image size ${(blob.size / (1024 * 1024)).toFixed(1)} MB exceeds inline vision limit.)`
        );
        continue;
      }

      const mimeType = artifact.mimeType || blob.type || "image/png";
      const base64 = await blobToBase64(blob);
      imageDataUris.push({
        artifactId: artifact.id,
        name: artifact.name,
        mimeType,
        dataUri: `data:${mimeType};base64,${base64}`,
      });
      includedArtifactIds.push(artifact.id);
      continue;
    }

    // Text-extractable artifacts (text, markdown, code, json, csv, log, html, svg, pdf)
    const fullText = await repo.readArtifactText(artifact.id);
    if (!fullText) {
      textSections.push(
        `### Attached Artifact: ${artifact.name} (v${artifact.currentVersion}, ${artifact.kind})\n(No extracted text available${artifact.isScannedPdf ? " — scanned PDF; attach specific pages as images for Vision models" : ""}.)`
      );
      includedArtifactIds.push(artifact.id);
      continue;
    }

    const fullTokens = estimateTokens(fullText);
    const header = `### Attached Artifact: ${artifact.name} (id: ${artifact.id}, v${artifact.currentVersion}, ${artifact.kind})`;

    if (fullTokens <= remainingTokens) {
      textSections.push(`${header}\n${fullText}`);
      remainingTokens = Math.max(0, remainingTokens - fullTokens);
      includedArtifactIds.push(artifact.id);
      continue;
    }

    // Large artifact -> use local BM25 excerpts for the current prompt
    const excerptBudgetTokens = Math.max(300, Math.min(remainingTokens, 2500));
    const hits = userPrompt.trim()
      ? (await searchManager.searchRoom(roomId, userPrompt, 12)).filter(
          (h) => h.artifactId === artifact.id
        )
      : [];

    if (hits.length > 0) {
      const excerptParts: string[] = [];
      let usedHere = 0;
      for (const hit of hits) {
        const block = `[${hit.citationLabel}]\n${hit.excerpt}`;
        const cost = estimateTokens(block);
        if (excerptParts.length > 0 && usedHere + cost > excerptBudgetTokens) {
          break;
        }
        excerptParts.push(block);
        usedHere += cost;
      }
      textSections.push(
        `${header} — showing top local BM25 excerpts (use \`read_artifact\` or \`search_room_artifacts\` for full details):\n${excerptParts.join("\n\n")}`
      );
      remainingTokens = Math.max(0, remainingTokens - usedHere);
      includedArtifactIds.push(artifact.id);
    } else {
      // Fallback: truncated head excerpt within remaining budget
      const maxChars = Math.max(400, excerptBudgetTokens * CHARS_PER_TOKEN);
      const preview = fullText.slice(0, maxChars);
      textSections.push(
        `${header} — large file preview (first ${preview.length} of ${fullText.length} chars; use \`read_artifact\` or \`search_room_artifacts\` to inspect more):\n${preview}\n... [truncated]`
      );
      remainingTokens = Math.max(0, remainingTokens - estimateTokens(preview));
      includedArtifactIds.push(artifact.id);
    }
  }

  const textContext =
    textSections.length > 0
      ? `## Attached Room Artifacts\n${textSections.join("\n\n")}`
      : "";

  return {
    textContext,
    imageDataUris,
    includedArtifactIds,
    skippedNonVisionImages: skippedNonVisionImages,
  };
}
