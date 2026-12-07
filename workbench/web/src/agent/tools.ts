/**
 * Unified Agent Tool Definitions & Execution Dispatch.
 *
 * Security & capability invariants (TRD §6.2 & §6.4):
 * - Enterprise search tools (`search_enterprise_knowledge`, `get_enterprise_document`,
 *   `list_enterprise_sources`) are AUTOMATICALLY OMITTED when
 *   `searchCapabilities.enabled === false`. `ask_knowledge` is NEVER exposed.
 * - Local Room tools (`search_room_artifacts`, `read_artifact`, `write_artifact`)
 *   NEVER expose `delete_artifact`. `write_artifact` creates version `v(n+1)` and
 *   indexes content into local BM25.
 * - Skills tool (`load_skill`) loads full `SKILL.md` body on demand (progressive disclosure).
 * - Dynamic enabled Org & Custom MCP tools (`mcp__<safeServer>__<toolName>`):
 *   strict HITL policy via `WorkbenchMcpClient.shouldAutoApprove`.
 * - Python execution (`run_python`) via `ExecutionProvider`, transferring selected
 *   room artifacts into `/workspace/inputs/`, promoting `/workspace/outputs/*` into
 *   versioned Room Artifacts + calling `onArtifactCreated`.
 * - All tool outputs are strictly truncated to `32 KiB` (`32768` UTF-8 bytes).
 */

import {
  TokenExpiredError,
  type Artifact,
  type ArtifactKind,
  type Citation,
  type ExecInputFile,
  type ExecOutputChunk,
  type ExecSkillScriptFile,
  type ExecutionProvider,
  type GatewayCatalogResponse,
  type GatewayClientInterface,
  type OrgSkill,
  type PersonalMcpServer,
  type PersonalSkill,
  type Room,
  type RoomSearchManagerInterface,
  type SearchCapabilitiesResponse,
  type WorkspaceRepository,
} from "../types/contracts";
import {
  inferMimeTypeFromFilename,
  MAX_INPUT_TOTAL_BYTES,
  SKILL_SLUG_PATTERN,
} from "../security/pyodideSandboxHost";
import { WorkbenchMcpClient, type McpServerTarget, type McpToolDefinition } from "./mcpClient";
import {
  formatLoadedSkillBundle,
  isPyodideExecutableScript,
  loadFullSkillBundle,
  readSkillBundledFile,
  validateSkillRelativePath,
} from "./skills";

export const MAX_TOOL_OUTPUT_BYTES = 32 * 1024; // 32 KiB (32768 bytes)

export interface OpenAiToolSchema {
  type: "function";
  function: {
    name: string;
    description: string;
    parameters: Record<string, unknown>;
  };
}

export interface ToolExecutionResult {
  output: string;
  truncated: boolean;
  isError: boolean;
  citations: Citation[];
  producedArtifactIds: string[];
  stdout?: string;
  stderr?: string;
}

export interface RegisteredTool {
  name: string;
  displayToolName: string;
  schema: OpenAiToolSchema;
  needsApproval: boolean;
  approvalKind: "mcp" | "python";
  serverId?: string;
  serverName?: string;
  execute: (
    args: Record<string, unknown>,
    ctx: {
      signal?: AbortSignal;
      onStreamOutput?: (chunk: ExecOutputChunk) => void;
    }
  ) => Promise<ToolExecutionResult>;
}

export interface BuildAgentToolSetOptions {
  room: Room;
  chatId: string;
  catalog: GatewayCatalogResponse;
  searchCapabilities: SearchCapabilitiesResponse;
  personalSkills: PersonalSkill[];
  personalMcpServers: PersonalMcpServer[];
  repo: WorkspaceRepository;
  gateway: GatewayClientInterface;
  searchManager: RoomSearchManagerInterface;
  executor: ExecutionProvider;
  mcpClient: WorkbenchMcpClient;
  attachedArtifactIds?: string[];
  loadedSkillSlugs?: Set<string>;
  onArtifactCreated?: (artifact: Artifact) => void;
  signal?: AbortSignal;
}

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder("utf-8", { fatal: false });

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

/**
 * Truncates tool output strictly to `maxBytes` UTF-8 bytes (default 32 KiB),
 * preserving valid UTF-8 / UTF-16 code points and appending a clear notice.
 */
export function truncateToolOutput(
  text: string,
  maxBytes: number = MAX_TOOL_OUTPUT_BYTES
): { text: string; truncated: boolean; originalBytes: number } {
  const input = String(text ?? "");
  const encoded = textEncoder.encode(input);
  const originalBytes = encoded.byteLength;

  if (originalBytes <= maxBytes) {
    return { text: input, truncated: false, originalBytes };
  }

  const notice = `\n... [truncated tool output at ${maxBytes} bytes; original was ${originalBytes} bytes]`;
  const noticeBytes = textEncoder.encode(notice).byteLength;
  const keepBudget = Math.max(0, maxBytes - noticeBytes);

  if (keepBudget === 0) {
    // Edge case: maxBytes smaller than notice itself
    const rawSlice = encoded.subarray(0, maxBytes);
    return {
      text: textDecoder.decode(rawSlice),
      truncated: true,
      originalBytes,
    };
  }

  // Walk back to a valid UTF-8 character start boundary so we never split a multi-byte sequence
  let cut = keepBudget;
  while (cut > 0 && (encoded[cut] & 0b1100_0000) === 0b1000_0000) {
    cut--;
  }

  const prefix = textDecoder.decode(encoded.subarray(0, cut));
  return {
    text: `${prefix}${notice}`,
    truncated: true,
    originalBytes,
  };
}

/**
 * Formats an MCP server ID + tool name into an OpenAI-safe function name:
 * `mcp__<safeServer>__<safeTool>`.
 */
export function formatMcpToolName(serverId: string, toolName: string): string {
  const safeServer = String(serverId || "server")
    .replace(/[^a-zA-Z0-9_-]/g, "_")
    .replace(/_+/g, "_")
    .replace(/^_|_$/g, "") || "server";
  const safeTool = String(toolName || "tool")
    .replace(/[^a-zA-Z0-9_-]/g, "_")
    .replace(/_+/g, "_")
    .replace(/^_|_$/g, "") || "tool";
  const full = `mcp__${safeServer}__${safeTool}`;
  return full.length <= 64 ? full : full.slice(0, 64);
}

export function detectArtifactKind(name: string, mimeType: string): ArtifactKind {
  const lowerName = name.toLowerCase();
  const lowerMime = mimeType.toLowerCase();

  if (lowerMime === "application/pdf" || lowerName.endsWith(".pdf")) return "pdf";
  if (lowerMime === "image/svg+xml" || lowerName.endsWith(".svg")) return "svg";
  if (lowerMime.startsWith("image/") || /\.(png|jpe?g|webp|gif)$/.test(lowerName)) return "image";
  if (lowerMime === "text/html" || /\.html?$/.test(lowerName)) return "html";
  if (lowerMime === "text/csv" || lowerName.endsWith(".csv")) return "csv";
  if (lowerMime === "application/json" || lowerName.endsWith(".json")) return "json";
  if (lowerMime === "text/markdown" || /\.(md|markdown)$/.test(lowerName)) return "markdown";
  if (lowerName.endsWith(".log")) return "log";
  if (/\.(py|ts|tsx|js|jsx|go|rs|java|c|cpp|h|sh|yaml|yml|toml|sql|xml|css)$/.test(lowerName)) {
    return "code";
  }
  return "text";
}

function isTextIndexableKind(kind: ArtifactKind): boolean {
  return (
    kind === "text" ||
    kind === "markdown" ||
    kind === "code" ||
    kind === "json" ||
    kind === "csv" ||
    kind === "log" ||
    kind === "html" ||
    kind === "svg"
  );
}

function makeCitationId(prefix: string, seed: string): string {
  const slug = seed.replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 24);
  return `${prefix}-${slug}-${Math.random().toString(36).slice(2, 8)}`;
}

function wrapOutput(
  rawText: string,
  opts?: {
    isError?: boolean;
    citations?: Citation[];
    producedArtifactIds?: string[];
    stdout?: string;
    stderr?: string;
  }
): ToolExecutionResult {
  const truncated = truncateToolOutput(rawText, MAX_TOOL_OUTPUT_BYTES);
  return {
    output: truncated.text,
    truncated: truncated.truncated,
    isError: opts?.isError ?? false,
    citations: opts?.citations ?? [],
    producedArtifactIds: opts?.producedArtifactIds ?? [],
    stdout: opts?.stdout,
    stderr: opts?.stderr,
  };
}

function validateSafeArtifactName(rawName: string): string {
  const trimmed = String(rawName ?? "").trim();
  if (!trimmed) {
    throw new Error("Artifact name must not be empty.");
  }
  if (trimmed.includes("..") || trimmed.includes("/") || trimmed.includes("\\") || trimmed.includes("\u0000")) {
    throw new Error(`Invalid artifact filename "${trimmed}": path separators and '..' are not allowed.`);
  }
  return trimmed;
}

async function findRoomArtifact(
  repo: WorkspaceRepository,
  roomId: string,
  nameOrId: string
): Promise<Artifact | null> {
  const needle = String(nameOrId ?? "").trim();
  if (!needle) return null;

  const artifacts = await repo.listArtifacts(roomId);
  const byId = artifacts.find((a) => a.id === needle);
  if (byId) return byId;

  const byExactName = artifacts.find((a) => a.name === needle);
  if (byExactName) return byExactName;

  const lower = needle.toLowerCase();
  return artifacts.find((a) => a.name.toLowerCase() === lower) ?? null;
}

function isAbortLikeError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const e = err as { name?: string; code?: string };
  return e.name === "AbortError" || e.code === "ABORT_ERR";
}

function resolveEnabledAndLoadedSkills(
  identifiers: Iterable<string>,
  orgSkills: OrgSkill[],
  personalSkills: PersonalSkill[]
): Array<
  | { scope: "personal"; slug: string; skill: PersonalSkill }
  | { scope: "org"; slug: string; skill: OrgSkill }
> {
  const resolved: Array<
    | { scope: "personal"; slug: string; skill: PersonalSkill }
    | { scope: "org"; slug: string; skill: OrgSkill }
  > = [];
  const seenSlugs = new Set<string>();

  for (const rawId of identifiers) {
    const trimmed = String(rawId ?? "").trim().toLowerCase();
    if (!trimmed) continue;

    // Personal skill overrides org skill with same slug
    const personal = personalSkills.find((p) => {
      const pSlug = p.slug.trim().toLowerCase();
      const pId = p.id.trim().toLowerCase();
      return (
        pSlug === trimmed ||
        pId === trimmed ||
        `personal:${pSlug}` === trimmed ||
        `personal:${pId}` === trimmed
      );
    });
    if (personal) {
      const slug = personal.slug.trim();
      const slugKey = slug.toLowerCase();
      if (!seenSlugs.has(slugKey) && SKILL_SLUG_PATTERN.test(slug)) {
        seenSlugs.add(slugKey);
        resolved.push({ scope: "personal", slug, skill: personal });
      }
      continue;
    }

    const org = orgSkills.find((o) => {
      const oSlug = o.slug.trim().toLowerCase();
      return oSlug === trimmed || `org:${oSlug}` === trimmed;
    });
    if (org) {
      const slug = org.slug.trim();
      const slugKey = slug.toLowerCase();
      if (!seenSlugs.has(slugKey) && SKILL_SLUG_PATTERN.test(slug)) {
        seenSlugs.add(slugKey);
        resolved.push({ scope: "org", slug, skill: org });
      }
    }
  }

  return resolved;
}

/**
 * Builds the complete set of tools available for an agent turn, respecting
 * search enablement, room MCP & skill config, and ExecutionProvider capabilities.
 */
export async function buildAgentToolSet(
  opts: BuildAgentToolSetOptions
): Promise<{
  tools: RegisteredTool[];
  toolMap: Map<string, RegisteredTool>;
  openAiTools: OpenAiToolSchema[];
  mcpDiscoveryWarnings: string[];
  loadedSkillSlugs: Set<string>;
}> {
  const {
    room,
    chatId,
    catalog,
    searchCapabilities,
    personalSkills,
    personalMcpServers,
    repo,
    gateway,
    searchManager,
    executor,
    mcpClient,
    attachedArtifactIds = [],
    onArtifactCreated,
    signal,
  } = opts;

  const loadedSkillSlugs = opts.loadedSkillSlugs ?? new Set<string>();
  const tools: RegisteredTool[] = [];
  const mcpDiscoveryWarnings: string[] = [];

  // -------------------------------------------------------------------------
  // 1. Enterprise Search Tools (OMITTED when searchCapabilities.enabled === false)
  //    NOTE: `ask_knowledge` is intentionally NEVER exposed.
  // -------------------------------------------------------------------------
  if (searchCapabilities.enabled) {
    const searchDisplay = searchCapabilities.display_name || "Enterprise Search";

    tools.push({
      name: "search_enterprise_knowledge",
      displayToolName: "search_enterprise_knowledge",
      needsApproval: false,
      approvalKind: "mcp",
      schema: {
        type: "function",
        function: {
          name: "search_enterprise_knowledge",
          description: `Search ${searchDisplay} for internal documents, tickets, wikis, PRs, and logs.`,
          parameters: {
            type: "object",
            properties: {
              query: { type: "string", description: "Search query string." },
              source_types: {
                type: "array",
                items: { type: "string" },
                description: "Optional filter of source types (e.g. ['jira', 'confluence']).",
              },
              limit: { type: "integer", description: "Max results (default 6, max 20)." },
            },
            required: ["query"],
          },
        },
      },
      execute: async (args, { signal: callSignal }) => {
        const query = String(args.query ?? "").trim();
        if (!query) {
          return wrapOutput("Error: 'query' parameter is required.", { isError: true });
        }
        const sourceTypes = Array.isArray(args.source_types)
          ? args.source_types.map(String).filter(Boolean)
          : room.defaultSearchScope.length > 0
            ? room.defaultSearchScope
            : undefined;
        const limit =
          typeof args.limit === "number" && args.limit > 0 ? Math.min(20, Math.floor(args.limit)) : 6;

        const resp = await gateway.searchQuery(
          { query, source_types: sourceTypes, limit, group_by_doc: true },
          callSignal
        );

        if (resp.results.length === 0) {
          return wrapOutput(`No enterprise results found for "${query}".`);
        }

        const citations: Citation[] = [];
        const lines: string[] = [
          `Found ${resp.results.length} results from ${resp.provider} (${resp.took_ms}ms):`,
        ];

        resp.results.forEach((hit, idx) => {
          const topSnippet = hit.snippets[0];
          const excerpt = topSnippet?.text || hit.excerpt_snapshot || "";
          citations.push({
            id: makeCitationId("ent", hit.external_doc_id),
            kind: "enterprise",
            provider: hit.provider || resp.provider,
            externalDocId: hit.external_doc_id,
            title: hit.title,
            canonicalUrl: hit.canonical_url,
            excerptSnapshot: excerpt.slice(0, 600),
            sourceType: hit.source_type,
            chunkIndex: topSnippet?.chunk_index,
          });
          lines.push(
            `\n[${idx + 1}] ${hit.title} (${hit.source_type}) — doc_id: ${hit.external_doc_id}\nURL: ${hit.canonical_url}\nExcerpt: ${excerpt}`
          );
        });

        return wrapOutput(lines.join("\n"), { citations });
      },
    });

    tools.push({
      name: "get_enterprise_document",
      displayToolName: "get_enterprise_document",
      needsApproval: false,
      approvalKind: "mcp",
      schema: {
        type: "function",
        function: {
          name: "get_enterprise_document",
          description: `Retrieve full chunk context for a specific document from ${searchDisplay} by external_doc_id.`,
          parameters: {
            type: "object",
            properties: {
              external_doc_id: { type: "string", description: "Document ID returned by search_enterprise_knowledge." },
              chunk_index: { type: "integer", description: "Optional chunk index to center context window around." },
              window: { type: "integer", description: "Number of neighboring chunks around chunk_index (default 2)." },
            },
            required: ["external_doc_id"],
          },
        },
      },
      execute: async (args, { signal: callSignal }) => {
        const docId = String(args.external_doc_id ?? "").trim();
        if (!docId) {
          return wrapOutput("Error: 'external_doc_id' parameter is required.", { isError: true });
        }
        const chunkIndex = typeof args.chunk_index === "number" ? args.chunk_index : undefined;
        const windowSize = typeof args.window === "number" ? args.window : 2;

        const doc = await gateway.getDocumentContext(docId, {
          chunkIndex,
          window: windowSize,
          signal: callSignal,
        });

        const joinedText = doc.chunks
          .map((c) => `[chunk ${c.chunk_index + 1}/${c.total_chunks}]\n${c.text}`)
          .join("\n\n");

        const citation: Citation = {
          id: makeCitationId("doc", doc.external_doc_id),
          kind: "enterprise",
          provider: doc.provider,
          externalDocId: doc.external_doc_id,
          title: doc.title || doc.external_doc_id,
          canonicalUrl: doc.canonical_url || "",
          excerptSnapshot: (doc.chunks[0]?.text ?? "").slice(0, 600),
          sourceType: doc.source_type,
          chunkIndex: doc.chunks[0]?.chunk_index,
        };

        return wrapOutput(
          `Document: ${doc.title || doc.external_doc_id}\nURL: ${doc.canonical_url || ""}\n\n${joinedText}`,
          { citations: [citation] }
        );
      },
    });

    tools.push({
      name: "list_enterprise_sources",
      displayToolName: "list_enterprise_sources",
      needsApproval: false,
      approvalKind: "mcp",
      schema: {
        type: "function",
        function: {
          name: "list_enterprise_sources",
          description: `List indexed sources available in ${searchDisplay}.`,
          parameters: {
            type: "object",
            properties: {},
          },
        },
      },
      execute: async (_args, { signal: callSignal }) => {
        let sources = searchCapabilities.sources;
        if (!sources || sources.length === 0) {
          try {
            const fresh = await gateway.getSearchCapabilities(callSignal);
            sources = fresh.sources;
          } catch {
            // Fall back to cached capabilities
          }
        }
        if (!sources || sources.length === 0) {
          return wrapOutput("No enterprise search sources reported.");
        }
        const summary = sources
          .map(
            (s) =>
              `- ${s.name} (type: ${s.source_type}, status: ${s.status}${typeof s.document_count === "number" ? `, docs: ${s.document_count}` : ""})`
          )
          .join("\n");
        return wrapOutput(`Available enterprise sources (${searchDisplay}):\n${summary}`);
      },
    });
  }

  // -------------------------------------------------------------------------
  // 2. Local Room Knowledge Tools (`delete_artifact` is NEVER exposed)
  // -------------------------------------------------------------------------
  tools.push({
    name: "search_room_artifacts",
    displayToolName: "search_room_artifacts",
    needsApproval: false,
    approvalKind: "mcp",
    schema: {
      type: "function",
      function: {
        name: "search_room_artifacts",
        description: "Search all local artifacts uploaded or created in this Room using code/log-aware BM25.",
        parameters: {
          type: "object",
          properties: {
            query: { type: "string", description: "Keywords, error code, ticket ID, or phrase to search." },
            limit: { type: "integer", description: "Maximum matching excerpts to return (default 6)." },
          },
          required: ["query"],
        },
      },
    },
    execute: async (args) => {
      const query = String(args.query ?? "").trim();
      if (!query) {
        return wrapOutput("Error: 'query' parameter is required.", { isError: true });
      }
      const limit =
        typeof args.limit === "number" && args.limit > 0 ? Math.min(20, Math.floor(args.limit)) : 6;
      const hits = await searchManager.searchRoom(room.id, query, limit);
      if (hits.length === 0) {
        return wrapOutput(`No room artifact matches found for "${query}".`);
      }

      const citations: Citation[] = hits.map((hit) => ({
        id: makeCitationId("art", hit.artifactId),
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

      const formatted = hits
        .map(
          (hit, idx) =>
            `[${idx + 1}] ${hit.citationLabel} (artifact_id: ${hit.artifactId}, score: ${hit.score.toFixed(2)})\n${hit.excerpt}`
        )
        .join("\n\n");

      return wrapOutput(formatted, { citations });
    },
  });

  tools.push({
    name: "read_artifact",
    displayToolName: "read_artifact",
    needsApproval: false,
    approvalKind: "mcp",
    schema: {
      type: "function",
      function: {
        name: "read_artifact",
        description: "Read the text contents (or specific line range / PDF page) of a local Room artifact.",
        parameters: {
          type: "object",
          properties: {
            name: { type: "string", description: "Artifact filename or ID in the current room." },
            start_line: { type: "integer", description: "Optional 1-indexed start line." },
            end_line: { type: "integer", description: "Optional 1-indexed end line (inclusive)." },
            page: { type: "integer", description: "Optional 1-indexed PDF page number." },
          },
          required: ["name"],
        },
      },
    },
    execute: async (args) => {
      const nameOrId = String(args.name ?? args.name_or_id ?? args.artifact_id ?? "").trim();
      if (!nameOrId) {
        return wrapOutput("Error: 'name' parameter is required.", { isError: true });
      }
      const artifact = await findRoomArtifact(repo, room.id, nameOrId);
      if (!artifact) {
        const available = (await repo.listArtifacts(room.id)).map((a) => a.name);
        return wrapOutput(
          `Artifact "${nameOrId}" not found in this room. Available artifacts: ${available.join(", ") || "(none)"}`,
          { isError: true }
        );
      }

      const text = await repo.readArtifactText(artifact.id);
      if (text === null) {
        return wrapOutput(
          `Artifact "${artifact.name}" (${artifact.mimeType}, ${artifact.sizeBytes} bytes) is binary and has no text view. Use run_python with input_files=["${artifact.name}"] to inspect binary files.`
        );
      }

      let body = text;
      let lineStart: number | undefined;
      let lineEnd: number | undefined;
      let pageNumber: number | undefined;

      if (typeof args.page === "number" && args.page >= 1) {
        const pages = text.split("\f");
        const pageIdx = Math.floor(args.page) - 1;
        if (pageIdx < pages.length) {
          body = pages[pageIdx];
          pageNumber = Math.floor(args.page);
        } else {
          return wrapOutput(
            `Requested page ${args.page} is out of range for "${artifact.name}" (${pages.length} page(s)).`,
            { isError: true }
          );
        }
      } else if (typeof args.start_line === "number" || typeof args.end_line === "number") {
        const allLines = text.split("\n");
        const start = Math.max(1, Math.floor(typeof args.start_line === "number" ? args.start_line : 1));
        const end = Math.min(
          allLines.length,
          Math.floor(typeof args.end_line === "number" ? args.end_line : start + 200)
        );
        lineStart = start;
        lineEnd = Math.max(start, end);
        body = allLines
          .slice(start - 1, lineEnd)
          .map((line, i) => `L${start + i}: ${line}`)
          .join("\n");
      }

      const citation: Citation = {
        id: makeCitationId("read", artifact.id),
        kind: "artifact",
        provider: "local-artifact",
        externalDocId: artifact.id,
        title: artifact.name,
        canonicalUrl: "",
        excerptSnapshot: body.slice(0, 600),
        pageNumber,
        lineStart,
        lineEnd,
      };

      const header = `Artifact: ${artifact.name} (v${artifact.currentVersion}, ${artifact.kind})${
        pageNumber ? ` — Page ${pageNumber}` : lineStart ? ` — L${lineStart}-L${lineEnd}` : ""
      }`;
      return wrapOutput(`${header}\n\n${body}`, { citations: [citation] });
    },
  });

  tools.push({
    name: "write_artifact",
    displayToolName: "write_artifact",
    needsApproval: false, // Non-destructive versioning with diff/revert (TRD §6.2)
    approvalKind: "mcp",
    schema: {
      type: "function",
      function: {
        name: "write_artifact",
        description:
          "Create or update a versioned Room Artifact (automatically creates v(n+1) and indexes it in local search).",
        parameters: {
          type: "object",
          properties: {
            name: { type: "string", description: "Filename (e.g. 'postmortem.md', 'timeline.html', 'summary.csv')." },
            content: { type: "string", description: "Full text content of the artifact." },
            change_summary: { type: "string", description: "Short summary of changes in this version." },
            mime_type: { type: "string", description: "Optional explicit MIME type." },
          },
          required: ["name", "content"],
        },
      },
    },
    execute: async (args) => {
      let safeName: string;
      try {
        safeName = validateSafeArtifactName(String(args.name ?? ""));
      } catch (err) {
        return wrapOutput(`Error: ${err instanceof Error ? err.message : String(err)}`, {
          isError: true,
        });
      }

      const content = typeof args.content === "string" ? args.content : String(args.content ?? "");
      const changeSummary =
        typeof args.change_summary === "string" && args.change_summary.trim()
          ? args.change_summary.trim()
          : "Authored by agent";
      const mimeType =
        typeof args.mime_type === "string" && args.mime_type.trim()
          ? args.mime_type.trim()
          : inferMimeTypeFromFilename(safeName);
      const kind = detectArtifactKind(safeName, mimeType);

      const existing = await findRoomArtifact(repo, room.id, safeName);
      const saved = await repo.saveArtifactVersion({
        roomId: room.id,
        artifactId: existing?.id,
        name: existing?.name ?? safeName,
        mimeType,
        kind,
        data: content,
        changeSummary,
        createdBy: "agent",
      });

      if (isTextIndexableKind(saved.artifact.kind)) {
        await searchManager.indexArtifact(room.id, saved.artifact, content);
      }

      onArtifactCreated?.(saved.artifact);

      return wrapOutput(
        `Saved artifact "${saved.artifact.name}" (id: ${saved.artifact.id}, version: v${saved.version.version}${
          saved.deduplicated ? ", unchanged/deduplicated" : ""
        }).`,
        { producedArtifactIds: [saved.artifact.id] }
      );
    },
  });

  // -------------------------------------------------------------------------
  // 3. Skills Progressive Disclosure Tools (`load_skill`, `read_skill_file`)
  // -------------------------------------------------------------------------
  tools.push({
    name: "load_skill",
    displayToolName: "load_skill",
    needsApproval: false,
    approvalKind: "mcp",
    schema: {
      type: "function",
      function: {
        name: "load_skill",
        description:
          "Load the full SKILL.md instructions and bundled file manifest (references/, templates/, scripts/) of an organization or personal skill by slug.",
        parameters: {
          type: "object",
          properties: {
            slug: { type: "string", description: "Skill slug from the Available Room Skills index." },
          },
          required: ["slug"],
        },
      },
    },
    execute: async (args, { signal: callSignal }) => {
      const slug = String(args.slug ?? "").trim();
      if (!slug) {
        return wrapOutput("Error: 'slug' parameter is required.", { isError: true });
      }
      try {
        const bundle = await loadFullSkillBundle(slug, {
          orgSkills: catalog.skills ?? [],
          personalSkills,
          repo,
          gateway,
          signal: callSignal,
        });
        if (!bundle) {
          return wrapOutput(
            `Skill "${slug}" was not found. Check the Available Room Skills index for valid slugs.`,
            { isError: true }
          );
        }
        loadedSkillSlugs.add(bundle.slug);
        return wrapOutput(formatLoadedSkillBundle(bundle));
      } catch (err) {
        if (err instanceof TokenExpiredError || callSignal?.aborted || isAbortLikeError(err)) {
          throw err;
        }
        return wrapOutput(
          `Error loading skill "${slug}": ${err instanceof Error ? err.message : String(err)}`,
          { isError: true }
        );
      }
    },
  });

  tools.push({
    name: "read_skill_file",
    displayToolName: "read_skill_file",
    needsApproval: false, // Read-only auto-approved tool (TRD §6.2 & §6.3)
    approvalKind: "mcp",
    schema: {
      type: "function",
      function: {
        name: "read_skill_file",
        description:
          "Read a bundled text file (references/, templates/, or scripts/) from an organization or personal skill using its canonical relative path.",
        parameters: {
          type: "object",
          properties: {
            slug: { type: "string", description: "Skill slug." },
            relative_path: {
              type: "string",
              description: "Canonical relative path inside the skill bundle (e.g. 'references/checklist.md', 'templates/report.md', 'scripts/summarize_csv.py').",
            },
          },
          required: ["slug", "relative_path"],
        },
      },
    },
    execute: async (args, { signal: callSignal }) => {
      const slug = String(args.slug ?? "").trim();
      const rawPath = String(args.relative_path ?? args.relativePath ?? args.path ?? "").trim();
      if (!slug) {
        return wrapOutput("Error: 'slug' parameter is required.", { isError: true });
      }
      if (!rawPath) {
        return wrapOutput("Error: 'relative_path' parameter is required.", { isError: true });
      }

      let safePath: string;
      try {
        safePath = validateSkillRelativePath(rawPath);
      } catch (err) {
        return wrapOutput(`Error: ${err instanceof Error ? err.message : String(err)}`, {
          isError: true,
        });
      }

      try {
        const file = await readSkillBundledFile(slug, safePath, {
          orgSkills: catalog.skills ?? [],
          personalSkills,
          repo,
          gateway,
          signal: callSignal,
        });
        return wrapOutput(
          `# Skill File: ${file.slug}/${file.relativePath} (${file.scope}, ${file.contentType})\n\n${file.text}`
        );
      } catch (err) {
        if (err instanceof TokenExpiredError || callSignal?.aborted || isAbortLikeError(err)) {
          throw err;
        }
        return wrapOutput(
          `Error reading skill file "${slug}/${safePath}": ${err instanceof Error ? err.message : String(err)}`,
          { isError: true }
        );
      }
    },
  });

  // -------------------------------------------------------------------------
  // 4. Dynamic Enabled Org & Custom MCP Tools
  // -------------------------------------------------------------------------
  const enabledMcpSet = new Set(room.enabledMcpIds ?? []);
  const mcpTargets: McpServerTarget[] = [];

  for (const orgServer of catalog.mcp_servers ?? []) {
    if (enabledMcpSet.has(orgServer.id)) {
      mcpTargets.push({ kind: "catalog", config: orgServer });
    }
  }

  if (catalog.mcp_policy?.allow_custom_urls) {
    for (const customServer of personalMcpServers ?? []) {
      if (enabledMcpSet.has(customServer.id)) {
        mcpTargets.push({ kind: "custom", config: customServer });
      }
    }
  }

  const usedToolNames = new Set(tools.map((t) => t.name));

  for (const target of mcpTargets) {
    let discovered: McpToolDefinition[] = [];
    try {
      discovered = await mcpClient.listTools(target, signal);
    } catch (err) {
      if (err instanceof TokenExpiredError) {
        throw err;
      }
      if (signal?.aborted) {
        throw err;
      }
      mcpDiscoveryWarnings.push(
        `Failed to list tools from MCP server "${target.config.name}": ${
          err instanceof Error ? err.message : String(err)
        }`
      );
      continue;
    }

    for (const mcpTool of discovered) {
      let qualifiedName = formatMcpToolName(target.config.id, mcpTool.name);
      if (usedToolNames.has(qualifiedName)) {
        let suffix = 2;
        while (usedToolNames.has(`${qualifiedName.slice(0, 60)}_${suffix}`)) {
          suffix++;
        }
        qualifiedName = `${qualifiedName.slice(0, 60)}_${suffix}`;
      }
      usedToolNames.add(qualifiedName);

      const autoApprove = mcpClient.shouldAutoApprove(mcpTool);

      tools.push({
        name: qualifiedName,
        displayToolName: mcpTool.name,
        needsApproval: !autoApprove,
        approvalKind: "mcp",
        serverId: mcpTool.serverId,
        serverName: mcpTool.serverName,
        schema: {
          type: "function",
          function: {
            name: qualifiedName,
            description:
              mcpTool.description ||
              `Invoke tool "${mcpTool.name}" on MCP server "${mcpTool.serverName}".`,
            parameters:
              mcpTool.inputSchema && typeof mcpTool.inputSchema === "object"
                ? mcpTool.inputSchema
                : { type: "object", properties: {} },
          },
        },
        execute: async (args, { signal: callSignal }) => {
          const result = await mcpClient.callTool(target, mcpTool.name, args, callSignal);
          return wrapOutput(result.text, { isError: result.isError });
        },
      });
    }
  }

  // -------------------------------------------------------------------------
  // 5. Isolated Python Execution Tool (`run_python`)
  // -------------------------------------------------------------------------
  if (executor.supportedLanguages.includes("python")) {
    tools.push({
      name: "run_python",
      displayToolName: "run_python",
      needsApproval: room.autoRunPython !== true,
      approvalKind: "python",
      schema: {
        type: "function",
        function: {
          name: "run_python",
          description:
            "Execute Python code in the isolated null-origin Pyodide WASM sandbox (numpy, pandas, matplotlib Agg, pillow, pypdf, openpyxl). Selected room artifacts are mounted at /workspace/inputs/<name>, and pure-Python scripts from enabled/loaded skills are mounted read-only at /workspace/skills/<slug>/scripts/<filename>. Any files written to /workspace/outputs/ are automatically promoted into versioned Room Artifacts.",
          parameters: {
            type: "object",
            properties: {
              code: { type: "string", description: "Python script to execute." },
              input_files: {
                type: "array",
                items: { type: "string" },
                description: "Optional list of room artifact filenames or IDs to mount in /workspace/inputs/.",
              },
              timeout_seconds: {
                type: "integer",
                description: "Optional timeout in seconds (default 60, max 120).",
              },
            },
            required: ["code"],
          },
        },
      },
      execute: async (args, { signal: callSignal, onStreamOutput }) => {
        const code = typeof args.code === "string" ? args.code : "";
        if (!code.trim()) {
          return wrapOutput("Error: 'code' parameter must be non-empty Python source.", {
            isError: true,
          });
        }

        // Resolve requested input_files (or fall back to attached artifacts if omitted)
        const requestedRefs: string[] = Array.isArray(args.input_files)
          ? args.input_files.map(String).filter(Boolean)
          : attachedArtifactIds;

        const inputFiles: ExecInputFile[] = [];
        const missingFiles: string[] = [];
        const seenNames = new Set<string>();
        let totalInputBytes = 0;

        for (const ref of requestedRefs) {
          const artifact = await findRoomArtifact(repo, room.id, ref);
          if (!artifact) {
            if (Array.isArray(args.input_files)) {
              missingFiles.push(ref);
            }
            continue;
          }
          if (seenNames.has(artifact.name)) {
            continue;
          }
          const blob = await repo.readArtifactBlob(artifact.id);
          if (!blob) {
            continue;
          }
          if (totalInputBytes + blob.size > MAX_INPUT_TOTAL_BYTES) {
            return wrapOutput(
              `Error: Selected input files exceed the 50 MB sandbox transfer limit (${(
                (totalInputBytes + blob.size) /
                (1024 * 1024)
              ).toFixed(2)} MB).`,
              { isError: true }
            );
          }
          const buffer = await readBlobAsArrayBuffer(blob);
          totalInputBytes += buffer.byteLength;
          seenNames.add(artifact.name);
          inputFiles.push({ name: artifact.name, data: buffer });
        }

        if (missingFiles.length > 0) {
          return wrapOutput(
            `Error: Input artifact(s) not found in this room: ${missingFiles.join(", ")}.`,
            { isError: true }
          );
        }

        // Collect pure-Python skill scripts (`scripts/*.py`) from room-enabled & loaded skills
        const skillScripts: ExecSkillScriptFile[] = [];
        const activeSkillIdentifiers = new Set<string>([
          ...(room.enabledSkillIds ?? []),
          ...Array.from(loadedSkillSlugs),
        ]);
        const activeSkills = resolveEnabledAndLoadedSkills(
          activeSkillIdentifiers,
          catalog.skills ?? [],
          personalSkills
        );

        for (const entry of activeSkills) {
          if (callSignal?.aborted) {
            throw new DOMException("The operation was aborted.", "AbortError");
          }
          if (entry.scope === "personal") {
            const files = (await repo.listPersonalSkillFiles?.(entry.skill.id)) ?? [];
            for (const file of files) {
              if (!isPyodideExecutableScript(file.relativePath)) {
                continue;
              }
              let canonicalRel: string;
              try {
                canonicalRel = validateSkillRelativePath(file.relativePath);
              } catch {
                continue;
              }
              let buffer: ArrayBuffer | null = null;
              if (repo.readPersonalSkillFileBlob) {
                const blob = await repo.readPersonalSkillFileBlob(entry.skill.id, canonicalRel);
                if (blob) {
                  buffer = await readBlobAsArrayBuffer(blob);
                }
              } else if (repo.readPersonalSkillFileText) {
                const text = await repo.readPersonalSkillFileText(entry.skill.id, canonicalRel);
                if (text !== null && text !== undefined) {
                  buffer = textEncoder.encode(text).slice().buffer;
                }
              }
              if (!buffer) {
                continue;
              }
              if (totalInputBytes + buffer.byteLength > MAX_INPUT_TOTAL_BYTES) {
                return wrapOutput(
                  `Error: Input files and skill scripts exceed the 50 MB sandbox transfer limit (${(
                    (totalInputBytes + buffer.byteLength) /
                    (1024 * 1024)
                  ).toFixed(2)} MB).`,
                  { isError: true }
                );
              }
              totalInputBytes += buffer.byteLength;
              skillScripts.push({
                slug: entry.slug,
                relativePath: canonicalRel,
                data: buffer,
              });
            }
          } else {
            const orgFiles = entry.skill.files ?? [];
            for (const file of orgFiles) {
              if (!isPyodideExecutableScript(file.relative_path) || file.executable_in_pyodide === false) {
                continue;
              }
              if (!gateway.getCatalogSkillFile) {
                continue;
              }
              let canonicalRel: string;
              try {
                canonicalRel = validateSkillRelativePath(file.relative_path);
              } catch {
                continue;
              }
              try {
                const fetched = await gateway.getCatalogSkillFile(entry.slug, canonicalRel, callSignal);
                const buffer = fetched.bytes
                  ? fetched.bytes.slice().buffer
                  : textEncoder.encode(fetched.text).slice().buffer;
                if (totalInputBytes + buffer.byteLength > MAX_INPUT_TOTAL_BYTES) {
                  return wrapOutput(
                    `Error: Input files and skill scripts exceed the 50 MB sandbox transfer limit (${(
                      (totalInputBytes + buffer.byteLength) /
                      (1024 * 1024)
                    ).toFixed(2)} MB).`,
                    { isError: true }
                  );
                }
                totalInputBytes += buffer.byteLength;
                skillScripts.push({
                  slug: entry.slug,
                  relativePath: canonicalRel,
                  data: buffer,
                });
              } catch (err) {
                if (err instanceof TokenExpiredError || callSignal?.aborted || isAbortLikeError(err)) {
                  throw err;
                }
                // Skip individual missing/unreachable optional skill script cleanly
              }
            }
          }
        }

        const timeoutMs =
          typeof args.timeout_seconds === "number" && args.timeout_seconds > 0
            ? Math.min(120, args.timeout_seconds) * 1000
            : 60_000;

        const execResult = await executor.execute(
          {
            chatId,
            code,
            language: "python",
            inputFiles,
            ...(skillScripts.length > 0 ? { skillScripts } : {}),
            timeoutMs,
          },
          (chunk) => {
            onStreamOutput?.(chunk);
          },
          callSignal
        );

        // Promote /workspace/outputs/* into versioned Room Artifacts + index text outputs in BM25
        const producedArtifactIds: string[] = [];
        const promotedDescriptions: string[] = [];

        for (const outFile of execResult.outputFiles) {
          const safeName = outFile.name.replace(/[/\\]+/g, "_").replace(/\.\./g, "_");
          const mimeType = outFile.mimeType || inferMimeTypeFromFilename(safeName);
          const kind = detectArtifactKind(safeName, mimeType);
          const existing = await findRoomArtifact(repo, room.id, safeName);

          const saved = await repo.saveArtifactVersion({
            roomId: room.id,
            artifactId: existing?.id,
            name: existing?.name ?? safeName,
            mimeType,
            kind,
            data: outFile.data,
            changeSummary: "Generated by run_python",
            createdBy: "python",
          });

          if (isTextIndexableKind(saved.artifact.kind)) {
            const decoded = textDecoder.decode(new Uint8Array(outFile.data));
            await searchManager.indexArtifact(room.id, saved.artifact, decoded);
          }

          onArtifactCreated?.(saved.artifact);
          producedArtifactIds.push(saved.artifact.id);
          promotedDescriptions.push(`${saved.artifact.name} (v${saved.version.version}, ${mimeType})`);
        }

        const sections: string[] = [
          `Python exit code: ${execResult.exitCode} (${execResult.durationMs}ms)${
            execResult.timedOut ? " [TIMED OUT]" : execResult.cancelled ? " [CANCELLED]" : ""
          }`,
        ];
        if (execResult.stdout.trim()) {
          sections.push(`STDOUT:\n${execResult.stdout.trimEnd()}`);
        }
        if (execResult.stderr.trim()) {
          sections.push(`STDERR:\n${execResult.stderr.trimEnd()}`);
        }
        if (promotedDescriptions.length > 0) {
          sections.push(`Promoted Room Artifacts:\n- ${promotedDescriptions.join("\n- ")}`);
        }

        return wrapOutput(sections.join("\n\n"), {
          isError: execResult.exitCode !== 0 || Boolean(execResult.timedOut),
          producedArtifactIds,
          stdout: execResult.stdout,
          stderr: execResult.stderr,
        });
      },
    });
  }

  const toolMap = new Map<string, RegisteredTool>();
  for (const tool of tools) {
    toolMap.set(tool.name, tool);
  }

  return {
    tools,
    toolMap,
    openAiTools: tools.map((t) => t.schema),
    mcpDiscoveryWarnings,
    loadedSkillSlugs,
  };
}
