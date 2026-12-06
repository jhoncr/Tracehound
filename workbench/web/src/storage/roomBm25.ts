/**
 * Code- and log-aware per-room BM25 local search (`RoomSearchManager`).
 *
 * Features:
 *  - Custom `tokenizeCodeAndLog`: preserves hyphenated IDs (`ENG-9912`, `KB-4021`),
 *    dotted/underscored symbols, and splits `camelCase` / `PascalCase` / `snake_case`
 *    while keeping full tokens.
 *  - Line-aligned overlapping chunker (~1200 chars, ~200 char overlap) tracking exact
 *    1-based `lineStart..lineEnd` (`app.log L120-L165`) and per-page PDF indexing
 *    (`spec.pdf (p. 14)`).
 *  - Exact-substring fallback for punctuation-heavy error codes, IPs, and stack traces.
 *  - Serialized MiniSearch cache persisted in `DeviceLocalStore.roomSearchIndex` under
 *    per-room Web Locks (`bm25:${roomId}`).
 */

import MiniSearch, { type Options as MiniSearchOptions } from "minisearch";
import type {
  Artifact,
  ArtifactKind,
  DeviceLocalStore,
  LocalSearchHit,
  RoomSearchManagerInterface,
  WorkspaceRepository,
} from "../types/contracts";
import { stripHtmlTags } from "./artifactKind";
import { withStorageLock } from "./locks";

const CHUNK_TARGET_CHARS = 1200;
const CHUNK_OVERLAP_CHARS = 200;
const PDF_PAGE_MAX_CHUNK_CHARS = 3600;
const EXCERPT_MAX_CHARS = 420;

interface IndexedChunkDoc {
  id: string;
  artifactId: string;
  artifactName: string;
  kind: ArtifactKind;
  text: string;
  pageNumber?: number;
  lineStart?: number;
  lineEnd?: number;
}

interface SerializedRoomIndex {
  version: 1;
  miniSearch: ReturnType<MiniSearch<IndexedChunkDoc>["toJSON"]>;
  chunks: IndexedChunkDoc[];
}

interface RoomIndexState {
  miniSearch: MiniSearch<IndexedChunkDoc>;
  chunksById: Map<string, IndexedChunkDoc>;
}

/**
 * Code & log-aware tokenizer:
 *  - Preserves hyphenated IDs (`ENG-9912`, `KB-4021`) and full compound identifiers
 *    (`getUserAuthToken`, `max_retry_count`, `app.log`).
 *  - Emits split `camelCase`, `PascalCase`, `snake_case`, `kebab-case`, and dotted
 *    sub-tokens alongside the full lowercased token so both exact ID lookups and
 *    sub-term queries match with strong BM25 ranking.
 */
export function tokenizeCodeAndLog(text: string): string[] {
  if (!text) {
    return [];
  }

  const tokens: string[] = [];
  const rawMatches = text.match(/[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*/g);
  if (!rawMatches) {
    return tokens;
  }

  for (const raw of rawMatches) {
    const fullLower = raw.toLowerCase();
    const emittedForRun = new Set<string>();
    tokens.push(fullLower);
    emittedForRun.add(fullLower);

    // Split on hyphens, underscores, and dots.
    const delimiterParts = raw.split(/[-_.]+/).filter((part) => part.length > 0);
    for (const part of delimiterParts) {
      const partLower = part.toLowerCase();
      if (!emittedForRun.has(partLower)) {
        tokens.push(partLower);
        emittedForRun.add(partLower);
      }

      // Split camelCase and PascalCase transitions (e.g. XMLHttpRequest -> xml, http, request).
      const camelParts = part
        .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
        .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
        .split(" ")
        .filter((s) => s.length > 0);

      if (camelParts.length > 1) {
        for (const sub of camelParts) {
          const subLower = sub.toLowerCase();
          if (!emittedForRun.has(subLower)) {
            tokens.push(subLower);
            emittedForRun.add(subLower);
          }
        }
      }
    }
  }

  return tokens;
}

function createMiniSearchOptions(): MiniSearchOptions<IndexedChunkDoc> {
  return {
    idField: "id",
    fields: ["text", "artifactName"],
    storeFields: [
      "artifactId",
      "artifactName",
      "kind",
      "text",
      "pageNumber",
      "lineStart",
      "lineEnd",
    ],
    tokenize: tokenizeCodeAndLog,
    processTerm: (term: string) => term.toLowerCase(),
  };
}

function createEmptyRoomState(): RoomIndexState {
  return {
    miniSearch: new MiniSearch<IndexedChunkDoc>(createMiniSearchOptions()),
    chunksById: new Map<string, IndexedChunkDoc>(),
  };
}

export interface TextLineChunk {
  text: string;
  lineStart: number;
  lineEnd: number;
}

/**
 * Splits text into line-aligned overlapping chunks (~1200 chars, ~200 char overlap),
 * preserving exact 1-based lineStart and lineEnd numbers.
 */
export function chunkTextByLines(
  text: string,
  targetChars = CHUNK_TARGET_CHARS,
  overlapChars = CHUNK_OVERLAP_CHARS
): TextLineChunk[] {
  const normalized = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  if (!normalized.trim()) {
    return [];
  }

  const lines = normalized.split("\n");
  const chunks: TextLineChunk[] = [];
  let startIdx = 0;

  while (startIdx < lines.length) {
    const firstLine = lines[startIdx];

    // Guard against a single extremely long line (e.g. minified JSON/CSV row).
    if (firstLine.length > targetChars * 1.5) {
      const step = Math.max(1, targetChars - overlapChars);
      for (let offset = 0; offset < firstLine.length; offset += step) {
        const slice = firstLine.slice(offset, offset + targetChars);
        if (slice.trim()) {
          chunks.push({
            text: slice,
            lineStart: startIdx + 1,
            lineEnd: startIdx + 1,
          });
        }
        if (offset + targetChars >= firstLine.length) {
          break;
        }
      }
      startIdx += 1;
      continue;
    }

    let endIdx = startIdx;
    let charCount = firstLine.length;

    while (endIdx + 1 < lines.length) {
      const nextLen = lines[endIdx + 1].length + 1; // +1 for newline
      if (charCount + nextLen > targetChars) {
        break;
      }
      endIdx += 1;
      charCount += nextLen;
    }

    const chunkText = lines.slice(startIdx, endIdx + 1).join("\n");
    if (chunkText.trim()) {
      chunks.push({
        text: chunkText,
        lineStart: startIdx + 1,
        lineEnd: endIdx + 1,
      });
    }

    if (endIdx >= lines.length - 1) {
      break;
    }

    // Walk backward from endIdx to collect ~overlapChars of trailing context lines.
    let overlapSum = 0;
    let nextStart = endIdx + 1;
    for (let i = endIdx; i > startIdx; i -= 1) {
      const lineLen = lines[i].length + 1;
      if (overlapSum + lineLen > overlapChars && nextStart <= endIdx) {
        break;
      }
      overlapSum += lineLen;
      nextStart = i;
      if (overlapSum >= overlapChars) {
        break;
      }
    }

    // Always advance by at least 1 line to guarantee termination.
    startIdx = Math.max(startIdx + 1, nextStart);
  }

  return chunks;
}

function buildChunksForArtifact(
  artifact: Artifact,
  textOrPages: string | string[]
): IndexedChunkDoc[] {
  const docs: IndexedChunkDoc[] = [];

  if (Array.isArray(textOrPages)) {
    let chunkSeq = 0;
    for (let i = 0; i < textOrPages.length; i += 1) {
      const pageNum = i + 1;
      const pageText = (textOrPages[i] ?? "").trim();
      if (!pageText) {
        continue;
      }
      if (pageText.length <= PDF_PAGE_MAX_CHUNK_CHARS) {
        docs.push({
          id: `${artifact.id}::p${pageNum}::${chunkSeq++}`,
          artifactId: artifact.id,
          artifactName: artifact.name,
          kind: artifact.kind,
          text: pageText,
          pageNumber: pageNum,
        });
      } else {
        const step = Math.max(1, CHUNK_TARGET_CHARS - CHUNK_OVERLAP_CHARS);
        for (let offset = 0; offset < pageText.length; offset += step) {
          const slice = pageText.slice(offset, offset + CHUNK_TARGET_CHARS).trim();
          if (slice) {
            docs.push({
              id: `${artifact.id}::p${pageNum}::${chunkSeq++}`,
              artifactId: artifact.id,
              artifactName: artifact.name,
              kind: artifact.kind,
              text: slice,
              pageNumber: pageNum,
            });
          }
          if (offset + CHUNK_TARGET_CHARS >= pageText.length) {
            break;
          }
        }
      }
    }
    return docs;
  }

  const rawText =
    artifact.kind === "html" || artifact.kind === "svg"
      ? stripHtmlTags(textOrPages)
      : textOrPages;

  const lineChunks = chunkTextByLines(rawText);
  for (let i = 0; i < lineChunks.length; i += 1) {
    const chunk = lineChunks[i];
    docs.push({
      id: `${artifact.id}::c${i}`,
      artifactId: artifact.id,
      artifactName: artifact.name,
      kind: artifact.kind,
      text: chunk.text,
      lineStart: chunk.lineStart,
      lineEnd: chunk.lineEnd,
    });
  }

  return docs;
}

function formatCitationLabel(chunk: Pick<IndexedChunkDoc, "artifactName" | "pageNumber" | "lineStart" | "lineEnd">): string {
  if (chunk.pageNumber !== undefined) {
    return `${chunk.artifactName} (p. ${chunk.pageNumber})`;
  }
  if (chunk.lineStart !== undefined && chunk.lineEnd !== undefined) {
    return `${chunk.artifactName} L${chunk.lineStart}-L${chunk.lineEnd}`;
  }
  return chunk.artifactName;
}

function extractFocusedExcerpt(text: string, query: string, matchedTerms: string[]): string {
  if (text.length <= EXCERPT_MAX_CHARS) {
    return text.trim();
  }

  const lowerText = text.toLowerCase();
  const lowerQuery = query.trim().toLowerCase();
  let matchIdx = lowerQuery ? lowerText.indexOf(lowerQuery) : -1;

  if (matchIdx === -1) {
    for (const term of matchedTerms) {
      const idx = lowerText.indexOf(term.toLowerCase());
      if (idx !== -1 && (matchIdx === -1 || idx < matchIdx)) {
        matchIdx = idx;
      }
    }
  }

  if (matchIdx === -1) {
    return `${text.slice(0, EXCERPT_MAX_CHARS).trim()}...`;
  }

  const half = Math.floor(EXCERPT_MAX_CHARS / 2);
  const start = Math.max(0, matchIdx - half);
  const end = Math.min(text.length, start + EXCERPT_MAX_CHARS);
  const prefix = start > 0 ? "..." : "";
  const suffix = end < text.length ? "..." : "";
  return `${prefix}${text.slice(start, end).trim()}${suffix}`;
}

const TEXT_REBUILDABLE_KINDS = new Set<ArtifactKind>([
  "text",
  "markdown",
  "code",
  "json",
  "csv",
  "log",
  "html",
  "svg",
]);

export class RoomSearchManager implements RoomSearchManagerInterface {
  private readonly repo: WorkspaceRepository;
  private readonly deviceStore: DeviceLocalStore;
  private readonly cache = new Map<string, RoomIndexState>();

  constructor(repo: WorkspaceRepository, deviceStore: DeviceLocalStore) {
    this.repo = repo;
    this.deviceStore = deviceStore;
  }

  tokenizeCodeAndLog(text: string): string[] {
    return tokenizeCodeAndLog(text);
  }

  private async loadRoomState(roomId: string): Promise<RoomIndexState | null> {
    const cached = this.cache.get(roomId);
    if (cached) {
      return cached;
    }

    const serialized = await this.deviceStore.getRoomSearchIndex(roomId);
    if (!serialized) {
      return null;
    }

    try {
      const parsed = JSON.parse(serialized) as SerializedRoomIndex;
      if (parsed && parsed.version === 1 && parsed.miniSearch && Array.isArray(parsed.chunks)) {
        const miniSearch = MiniSearch.loadJS<IndexedChunkDoc>(
          parsed.miniSearch,
          createMiniSearchOptions()
        );
        const chunksById = new Map<string, IndexedChunkDoc>();
        for (const chunk of parsed.chunks) {
          chunksById.set(chunk.id, chunk);
        }
        const state: RoomIndexState = { miniSearch, chunksById };
        this.cache.set(roomId, state);
        return state;
      }
    } catch {
      // Corrupt or stale derived cache — caller can rebuild cleanly.
    }
    return null;
  }

  private async persistRoomState(roomId: string, state: RoomIndexState): Promise<void> {
    this.cache.set(roomId, state);
    const payload: SerializedRoomIndex = {
      version: 1,
      miniSearch: state.miniSearch.toJSON(),
      chunks: Array.from(state.chunksById.values()),
    };
    await this.deviceStore.setRoomSearchIndex(roomId, JSON.stringify(payload));
  }

  private removeArtifactFromState(state: RoomIndexState, artifactId: string): number {
    let removed = 0;
    for (const [chunkId, chunk] of Array.from(state.chunksById.entries())) {
      if (chunk.artifactId === artifactId) {
        if (state.miniSearch.has(chunkId)) {
          state.miniSearch.discard(chunkId);
        }
        state.chunksById.delete(chunkId);
        removed += 1;
      }
    }
    if (removed > 0 && state.miniSearch.dirtCount > 32) {
      state.miniSearch.vacuum();
    }
    return removed;
  }

  async indexArtifact(
    roomId: string,
    artifact: Artifact,
    textOrPages: string | string[]
  ): Promise<void> {
    await withStorageLock(`bm25:${roomId}`, async () => {
      const state = (await this.loadRoomState(roomId)) ?? createEmptyRoomState();
      this.removeArtifactFromState(state, artifact.id);

      const newChunks = buildChunksForArtifact(artifact, textOrPages);
      for (const chunk of newChunks) {
        state.chunksById.set(chunk.id, chunk);
        state.miniSearch.add(chunk);
      }

      await this.persistRoomState(roomId, state);
    });
  }

  async removeArtifact(roomId: string, artifactId: string): Promise<void> {
    await withStorageLock(`bm25:${roomId}`, async () => {
      const state = await this.loadRoomState(roomId);
      if (!state) {
        return;
      }
      const removed = this.removeArtifactFromState(state, artifactId);
      if (removed > 0) {
        await this.persistRoomState(roomId, state);
      }
    });
  }

  async rebuildRoomIndex(roomId: string): Promise<void> {
    await withStorageLock(`bm25:${roomId}`, async () => {
      const artifacts = await this.repo.listArtifacts(roomId);
      const state = createEmptyRoomState();

      // Preserve any previously extracted PDF pages for artifacts that still exist
      // in the room if PDF re-extraction is unavailable in the current environment.
      const prevState = await this.loadRoomState(roomId);
      const prevPdfPages = new Map<string, Map<number, string>>();
      if (prevState) {
        for (const chunk of prevState.chunksById.values()) {
          if (chunk.kind === "pdf" && chunk.pageNumber !== undefined) {
            let pages = prevPdfPages.get(chunk.artifactId);
            if (!pages) {
              pages = new Map<number, string>();
              prevPdfPages.set(chunk.artifactId, pages);
            }
            const existing = pages.get(chunk.pageNumber) ?? "";
            pages.set(chunk.pageNumber, existing ? `${existing}\n${chunk.text}` : chunk.text);
          }
        }
      }

      for (const artifact of artifacts) {
        if (TEXT_REBUILDABLE_KINDS.has(artifact.kind)) {
          const text = await this.repo.readArtifactText(artifact.id);
          if (text) {
            const chunks = buildChunksForArtifact(artifact, text);
            for (const chunk of chunks) {
              state.chunksById.set(chunk.id, chunk);
              state.miniSearch.add(chunk);
            }
          }
        } else if (artifact.kind === "pdf") {
          const savedPages = prevPdfPages.get(artifact.id);
          if (savedPages && savedPages.size > 0) {
            const maxPage = Math.max(...Array.from(savedPages.keys()));
            const pageArray: string[] = [];
            for (let p = 1; p <= maxPage; p += 1) {
              pageArray.push(savedPages.get(p) ?? "");
            }
            const chunks = buildChunksForArtifact(artifact, pageArray);
            for (const chunk of chunks) {
              state.chunksById.set(chunk.id, chunk);
              state.miniSearch.add(chunk);
            }
          }
        }
      }

      await this.persistRoomState(roomId, state);
    });
  }

  async searchRoom(roomId: string, query: string, limit = 8): Promise<LocalSearchHit[]> {
    const trimmed = query.trim();
    if (!trimmed) {
      return [];
    }

    let state = await this.loadRoomState(roomId);
    if (!state) {
      const artifacts = await this.repo.listArtifacts(roomId);
      if (artifacts.length === 0) {
        return [];
      }
      await this.rebuildRoomIndex(roomId);
      state = await this.loadRoomState(roomId);
      if (!state) {
        return [];
      }
    }

    if (state.chunksById.size === 0) {
      return [];
    }

    const queryLower = trimmed.toLowerCase();
    const queryTokens = tokenizeCodeAndLog(trimmed);

    // 1. BM25 search via MiniSearch (avoid fuzzy matching on numeric/code IDs like ENG-9912).
    const bm25Results =
      queryTokens.length > 0
        ? state.miniSearch.search(trimmed, {
            boost: { artifactName: 1.5, text: 1 },
            prefix: (term) => term.length >= 3,
            fuzzy: (term) => (term.length >= 5 && !/\d/.test(term) ? 0.15 : false),
          })
        : [];

    const hitsByChunkId = new Map<string, LocalSearchHit>();
    let maxBm25Score = 0;

    for (const res of bm25Results) {
      const chunkId = String(res.id);
      const chunk = state.chunksById.get(chunkId);
      if (!chunk) {
        continue;
      }
      if (res.score > maxBm25Score) {
        maxBm25Score = res.score;
      }

      const exactInText = chunk.text.toLowerCase().includes(queryLower);
      const exactInName = chunk.artifactName.toLowerCase().includes(queryLower);
      const score = exactInText ? res.score + 2.0 : exactInName ? res.score + 1.0 : res.score;

      hitsByChunkId.set(chunkId, {
        artifactId: chunk.artifactId,
        artifactName: chunk.artifactName,
        kind: chunk.kind,
        score,
        excerpt: extractFocusedExcerpt(chunk.text, trimmed, res.terms),
        matchType: "bm25",
        pageNumber: chunk.pageNumber,
        lineStart: chunk.lineStart,
        lineEnd: chunk.lineEnd,
        citationLabel: formatCitationLabel(chunk),
      });
    }

    // 2. Exact-substring fallback for punctuation-sensitive error codes, stack traces,
    //    or mid-token substrings that tokenization might not isolate.
    const exactFallbackScore = Math.max(maxBm25Score * 1.25, 10);
    for (const chunk of state.chunksById.values()) {
      const matchesText = chunk.text.toLowerCase().includes(queryLower);
      if (!matchesText) {
        continue;
      }

      const existing = hitsByChunkId.get(chunk.id);
      if (!existing) {
        hitsByChunkId.set(chunk.id, {
          artifactId: chunk.artifactId,
          artifactName: chunk.artifactName,
          kind: chunk.kind,
          score: exactFallbackScore,
          excerpt: extractFocusedExcerpt(chunk.text, trimmed, [trimmed]),
          matchType: "exact",
          pageNumber: chunk.pageNumber,
          lineStart: chunk.lineStart,
          lineEnd: chunk.lineEnd,
          citationLabel: formatCitationLabel(chunk),
        });
      } else if (queryTokens.length === 0) {
        existing.matchType = "exact";
        existing.score = exactFallbackScore;
      }
    }

    return Array.from(hitsByChunkId.values())
      .sort((a, b) => b.score - a.score)
      .slice(0, Math.max(1, limit));
  }

  /** Clears in-memory cache (helpful in tests to verify persistence reload from DeviceLocalStore). */
  clearMemoryCache(roomId?: string): void {
    if (roomId) {
      this.cache.delete(roomId);
    } else {
      this.cache.clear();
    }
  }
}
