/**
 * Unified `.zip` Export & Import (`zipArchive.ts`) built in-browser via `fflate`.
 *
 * Covers BOTH single-room sharing (`exportRoomZip`) and full-workspace backup
 * (`exportWorkspaceZip`) using the human-readable + lossless layout from TRD §5.3:
 *
 *   Single-room archive:
 *     manifest/state.json          # schemaVersion: 1 lossless metadata
 *     README.md                    # human-readable room index
 *     chats/01-<slug>.md           # clean Markdown transcripts with canonical links
 *     artifacts/<name>             # current version payloads
 *     skills/<slug>.SKILL.md       # personal skills referenced by room
 *     pins.json                    # provider-neutral pinned docs
 *
 *   Full-workspace archive:
 *     manifest/state.json
 *     README.md
 *     skills/<slug>.SKILL.md
 *     rooms/<room-slug>/README.md
 *     rooms/<room-slug>/chats/01-<slug>.md
 *     rooms/<room-slug>/artifacts/<name>
 *     rooms/<room-slug>/pins.json
 *
 * Security & Hardening:
 *  - ZERO credentials are ever exported (structurally unreachable + recursively stripped).
 *  - Import strictly rejects path traversal (`../`, `..\\`, leading `/`, Windows drives, NUL bytes).
 *  - Enforces pre-decompression AND streaming decompressed size cap (250 MB),
 *    file count cap (2000), and compression-ratio cap (<= 100:1 zip-bomb guard).
 *  - Strips any credential-like fields recursively from imported manifests.
 *  - Respects `enableImportedSkills` and `enableImportedMcpServers` options.
 */

import {
  Unzip,
  UnzipInflate,
  UnzipPassThrough,
  unzipSync,
  zipSync,
  type UnzipFileInfo,
  type Zippable,
} from "fflate";
import type {
  Artifact,
  ArtifactVersion,
  Chat,
  Message,
  PersonalMcpServer,
  PersonalSkill,
  PinnedDoc,
  Room,
  WorkspaceRepository,
  ZipImportOptions,
  ZipImportPreview,
} from "../types/contracts";
import { formatChatAsShareableSummary } from "../utils/exportCopy";
import { toUint8Array } from "./cryptoUtils";
import type { RoomSearchManager } from "./roomBm25";

export const ZIP_SCHEMA_VERSION = 1;

export const ZIP_IMPORT_LIMITS = {
  MAX_UNCOMPRESSED_BYTES: 250 * 1024 * 1024, // 250 MB
  MAX_FILE_COUNT: 2000,
  MAX_COMPRESSION_RATIO: 100, // <= 100:1 zip-bomb guard
  MIN_BYTES_FOR_RATIO_CHECK: 1024, // ignore tiny metadata files < 1 KiB
} as const;

export class ZipSecurityError extends Error {
  readonly code:
    | "path_traversal"
    | "file_count_exceeded"
    | "size_limit_exceeded"
    | "zip_bomb_ratio"
    | "invalid_archive";

  constructor(
    code:
      | "path_traversal"
      | "file_count_exceeded"
      | "size_limit_exceeded"
      | "zip_bomb_ratio"
      | "invalid_archive",
    message: string
  ) {
    super(message);
    this.name = "ZipSecurityError";
    this.code = code;
  }
}

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder("utf-8");

interface SerializedArchiveManifest {
  schemaVersion: number;
  scope: "room" | "workspace";
  exportedAt: string;
  rooms: Room[];
  chats: Chat[];
  messages: Message[];
  artifacts: Artifact[];
  artifactVersions: ArtifactVersion[];
  pinnedDocs: PinnedDoc[];
  personalSkills: PersonalSkill[];
  personalMcpServers: PersonalMcpServer[];
  /** Maps `${artifactId}:v${version}` -> archive entry path. */
  artifactVersionPaths: Record<string, string>;
}

const FORBIDDEN_CREDENTIAL_KEYS = new Set([
  "token",
  "tokens",
  "llmtoken",
  "searchtoken",
  "mcptoken",
  "apikey",
  "apikeys",
  "authorization",
  "xmcpauthorization",
  "xsearchauthorization",
  "credential",
  "credentials",
  "secret",
  "secrets",
  "password",
  "passwd",
  "bearer",
  "accesstoken",
  "refreshtoken",
  "idtoken",
  "clientsecret",
  "authheader",
  "privatekey",
  "sessiontoken",
]);

function isCredentialFieldName(key: string): boolean {
  const normalized = key.toLowerCase().replace(/[-_\s]/g, "");
  return FORBIDDEN_CREDENTIAL_KEYS.has(normalized);
}

/**
 * Recursively clones an object/array while stripping any credential-like fields.
 */
export function stripCredentialFields<T>(
  value: T,
  strippedPaths: string[] = [],
  pathPrefix = ""
): T {
  if (value === null || value === undefined || typeof value !== "object") {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item, idx) =>
      stripCredentialFields(item, strippedPaths, `${pathPrefix}[${idx}]`)
    ) as unknown as T;
  }

  const out: Record<string, unknown> = {};
  for (const [key, val] of Object.entries(value as Record<string, unknown>)) {
    const fieldPath = pathPrefix ? `${pathPrefix}.${key}` : key;
    if (isCredentialFieldName(key)) {
      strippedPaths.push(fieldPath);
      continue;
    }
    out[key] = stripCredentialFields(val, strippedPaths, fieldPath);
  }
  return out as T;
}

function slugify(value: string, fallback = "item"): string {
  const slug = value
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60);
  return slug || fallback;
}

function sanitizeArchiveFilename(name: string, fallback = "artifact"): string {
  const base = name.split(/[\\/]/).pop() ?? name;
  const cleaned = base
    .replace(/[\x00-\x1f<>:"|?*]/g, "_")
    .replace(/^\.+/, "")
    .trim();
  if (!cleaned || cleaned === "." || cleaned === "..") {
    return fallback;
  }
  return cleaned.slice(0, 160);
}

function uniquePath(desiredPath: string, usedPaths: Set<string>): string {
  if (!usedPaths.has(desiredPath)) {
    usedPaths.add(desiredPath);
    return desiredPath;
  }
  const slashIdx = desiredPath.lastIndexOf("/");
  const dir = slashIdx >= 0 ? desiredPath.slice(0, slashIdx + 1) : "";
  const filename = slashIdx >= 0 ? desiredPath.slice(slashIdx + 1) : desiredPath;
  const dotIdx = filename.lastIndexOf(".");
  const stem = dotIdx > 0 ? filename.slice(0, dotIdx) : filename;
  const ext = dotIdx > 0 ? filename.slice(dotIdx) : "";

  let counter = 2;
  while (true) {
    const candidate = `${dir}${stem}-${counter}${ext}`;
    if (!usedPaths.has(candidate)) {
      usedPaths.add(candidate);
      return candidate;
    }
    counter += 1;
  }
}

function formatSkillMarkdownFile(skill: PersonalSkill): string {
  const body = skill.bodyMarkdown.trim();
  if (body.startsWith("---\n") || body.startsWith("---\r\n")) {
    return `${body}\n`;
  }
  const safeName = skill.name.replace(/"/g, '\\"');
  const safeDesc = skill.description.replace(/"/g, '\\"');
  return [
    "---",
    `name: "${safeName}"`,
    `slug: "${skill.slug}"`,
    `description: "${safeDesc}"`,
    "---",
    "",
    body,
    "",
  ].join("\n");
}

function buildRoomReadme(
  room: Room,
  chats: Array<{ chat: Chat; path: string }>,
  artifacts: Array<{ artifact: Artifact; path: string }>,
  pins: PinnedDoc[],
  skills: PersonalSkill[]
): string {
  const lines: string[] = [];
  lines.push(`# ${room.name}`);
  lines.push("");
  if (room.description.trim()) {
    lines.push(room.description.trim());
    lines.push("");
  }
  lines.push(`- **Exported:** ${new Date().toISOString()}`);
  lines.push(`- **Chats:** ${chats.length}`);
  lines.push(`- **Artifacts:** ${artifacts.length}`);
  lines.push(`- **Pinned Documents:** ${pins.length}`);
  lines.push("");

  if (chats.length > 0) {
    lines.push("## Chats");
    lines.push("");
    for (const item of chats) {
      lines.push(`- [${item.chat.title}](./${item.path})`);
    }
    lines.push("");
  }

  if (artifacts.length > 0) {
    lines.push("## Artifacts");
    lines.push("");
    for (const item of artifacts) {
      lines.push(
        `- [${item.artifact.name}](./${item.path}) (${item.artifact.kind}, v${item.artifact.currentVersion}, ${item.artifact.sizeBytes} bytes)`
      );
    }
    lines.push("");
  }

  if (pins.length > 0) {
    lines.push("## Pinned Documents");
    lines.push("");
    for (const pin of pins) {
      lines.push(`- **${pin.title}** (${pin.sourceType}) — ${pin.canonicalUrl}`);
    }
    lines.push("");
  }

  if (skills.length > 0) {
    lines.push("## Personal Skills");
    lines.push("");
    for (const skill of skills) {
      lines.push(`- \`${skill.slug}\` — ${skill.name}: ${skill.description}`);
    }
    lines.push("");
  }

  return `${lines.join("\n").trimEnd()}\n`;
}

async function packRoomIntoZip(
  repo: WorkspaceRepository,
  room: Room,
  prefix: string,
  files: Zippable,
  usedPaths: Set<string>,
  manifest: SerializedArchiveManifest,
  roomSkills: PersonalSkill[]
): Promise<{
  chatCount: number;
  artifactCount: number;
  pinCount: number;
}> {
  const chats = await repo.listChats(room.id);
  const orderedChats = [...chats].sort((a, b) => a.createdAt.localeCompare(b.createdAt));
  const pins = await repo.listPinnedDocs(room.id);
  const artifacts = await repo.listArtifacts(room.id);

  manifest.rooms.push(room);
  manifest.pinnedDocs.push(...pins);

  const chatLinks: Array<{ chat: Chat; path: string }> = [];
  for (let i = 0; i < orderedChats.length; i += 1) {
    const chat = orderedChats[i];
    const messages = await repo.listMessages(chat.id);
    manifest.chats.push(chat);
    manifest.messages.push(...messages);

    const num = String(i + 1).padStart(2, "0");
    const relChatPath = `chats/${num}-${slugify(chat.title, "chat")}.md`;
    const fullChatPath = uniquePath(`${prefix}${relChatPath}`, usedPaths);
    const md = formatChatAsShareableSummary(room, chat, messages, pins);
    files[fullChatPath] = textEncoder.encode(md);
    chatLinks.push({ chat, path: fullChatPath.slice(prefix.length) });
  }

  const artifactLinks: Array<{ artifact: Artifact; path: string }> = [];
  for (const artifact of artifacts) {
    const versions = await repo.listArtifactVersions(artifact.id);
    manifest.artifacts.push(artifact);
    manifest.artifactVersions.push(...versions);

    const safeName = sanitizeArchiveFilename(artifact.name, `artifact-${artifact.id.slice(0, 8)}`);
    const currentFullPath = uniquePath(`${prefix}artifacts/${safeName}`, usedPaths);

    let currentWritten = false;
    for (const ver of versions) {
      const blob = await repo.readArtifactBlob(artifact.id, ver.version);
      if (!blob) {
        continue;
      }
      const bytes = await toUint8Array(blob);
      const isCurrent = ver.version === artifact.currentVersion;
      const entryPath = isCurrent
        ? currentFullPath
        : uniquePath(`manifest/versions/${artifact.id}/v${ver.version}`, usedPaths);

      files[entryPath] = bytes;
      manifest.artifactVersionPaths[`${artifact.id}:v${ver.version}`] = entryPath;
      if (isCurrent) {
        currentWritten = true;
      }
    }

    if (!currentWritten) {
      const blob = await repo.readArtifactBlob(artifact.id);
      if (blob) {
        files[currentFullPath] = await toUint8Array(blob);
        manifest.artifactVersionPaths[`${artifact.id}:v${artifact.currentVersion}`] = currentFullPath;
        currentWritten = true;
      }
    }

    if (currentWritten) {
      artifactLinks.push({ artifact, path: currentFullPath.slice(prefix.length) });
    }
  }

  // Provider-neutral pinned docs file
  const pinsPath = uniquePath(`${prefix}pins.json`, usedPaths);
  files[pinsPath] = textEncoder.encode(JSON.stringify(stripCredentialFields(pins), null, 2));

  // Room README
  const readmePath = uniquePath(`${prefix}README.md`, usedPaths);
  files[readmePath] = textEncoder.encode(
    buildRoomReadme(room, chatLinks, artifactLinks, pins, roomSkills)
  );

  return {
    chatCount: orderedChats.length,
    artifactCount: artifacts.length,
    pinCount: pins.length,
  };
}

export async function exportRoomZip(repo: WorkspaceRepository, roomId: string): Promise<Blob> {
  const room = await repo.getRoom(roomId);
  if (!room) {
    throw new Error(`Room '${roomId}' not found.`);
  }

  const [allSkills, allMcpServers] = await Promise.all([
    repo.listPersonalSkills(),
    repo.listPersonalMcpServers(),
  ]);

  const enabledSkillSet = new Set(room.enabledSkillIds);
  const enabledMcpSet = new Set(room.enabledMcpIds);

  const roomSkills = allSkills.filter(
    (s) => enabledSkillSet.has(s.id) || enabledSkillSet.has(s.slug)
  );
  const roomMcpServers = allMcpServers.filter((m) => enabledMcpSet.has(m.id));

  const files: Zippable = {};
  const usedPaths = new Set<string>();
  const manifest: SerializedArchiveManifest = {
    schemaVersion: ZIP_SCHEMA_VERSION,
    scope: "room",
    exportedAt: new Date().toISOString(),
    rooms: [],
    chats: [],
    messages: [],
    artifacts: [],
    artifactVersions: [],
    pinnedDocs: [],
    personalSkills: roomSkills,
    personalMcpServers: roomMcpServers,
    artifactVersionPaths: {},
  };

  await packRoomIntoZip(repo, room, "", files, usedPaths, manifest, roomSkills);

  for (const skill of roomSkills) {
    const skillPath = uniquePath(`skills/${slugify(skill.slug, "skill")}.SKILL.md`, usedPaths);
    files[skillPath] = textEncoder.encode(formatSkillMarkdownFile(skill));
  }

  const cleanManifest = stripCredentialFields(manifest);
  files["manifest/state.json"] = textEncoder.encode(JSON.stringify(cleanManifest, null, 2));

  const zipped = zipSync(files, { level: 6 });
  const copy = new Uint8Array(zipped.byteLength);
  copy.set(zipped);
  return new Blob([copy.buffer], { type: "application/zip" });
}

export async function exportWorkspaceZip(repo: WorkspaceRepository): Promise<Blob> {
  const [rooms, allSkills, allMcpServers] = await Promise.all([
    repo.listRooms(),
    repo.listPersonalSkills(),
    repo.listPersonalMcpServers(),
  ]);

  const files: Zippable = {};
  const usedPaths = new Set<string>();
  const manifest: SerializedArchiveManifest = {
    schemaVersion: ZIP_SCHEMA_VERSION,
    scope: "workspace",
    exportedAt: new Date().toISOString(),
    rooms: [],
    chats: [],
    messages: [],
    artifacts: [],
    artifactVersions: [],
    pinnedDocs: [],
    personalSkills: allSkills,
    personalMcpServers: allMcpServers,
    artifactVersionPaths: {},
  };

  const usedRoomSlugs = new Set<string>();
  const roomIndexLines: string[] = [
    "# AI Workbench Workspace Backup",
    "",
    `- **Exported:** ${manifest.exportedAt}`,
    `- **Rooms:** ${rooms.length}`,
    `- **Personal Skills:** ${allSkills.length}`,
    `- **Custom MCP Servers:** ${allMcpServers.length}`,
    "",
    "## Rooms",
    "",
  ];

  for (const room of rooms) {
    let roomSlug = slugify(room.name, "room");
    if (usedRoomSlugs.has(roomSlug)) {
      let n = 2;
      while (usedRoomSlugs.has(`${roomSlug}-${n}`)) {
        n += 1;
      }
      roomSlug = `${roomSlug}-${n}`;
    }
    usedRoomSlugs.add(roomSlug);

    const prefix = `rooms/${roomSlug}/`;
    const enabledSkillSet = new Set(room.enabledSkillIds);
    const roomSkills = allSkills.filter(
      (s) => enabledSkillSet.has(s.id) || enabledSkillSet.has(s.slug)
    );
    const counts = await packRoomIntoZip(repo, room, prefix, files, usedPaths, manifest, roomSkills);
    roomIndexLines.push(
      `- [${room.name}](./${prefix}README.md) — ${counts.chatCount} chat(s), ${counts.artifactCount} artifact(s), ${counts.pinCount} pin(s)`
    );
  }

  for (const skill of allSkills) {
    const skillPath = uniquePath(`skills/${slugify(skill.slug, "skill")}.SKILL.md`, usedPaths);
    files[skillPath] = textEncoder.encode(formatSkillMarkdownFile(skill));
  }

  if (allSkills.length > 0) {
    roomIndexLines.push("", "## Personal Skills", "");
    for (const skill of allSkills) {
      roomIndexLines.push(`- \`${skill.slug}\` — ${skill.name}`);
    }
  }

  files["README.md"] = textEncoder.encode(`${roomIndexLines.join("\n").trimEnd()}\n`);
  const cleanManifest = stripCredentialFields(manifest);
  files["manifest/state.json"] = textEncoder.encode(JSON.stringify(cleanManifest, null, 2));

  const zipped = zipSync(files, { level: 6 });
  const copy = new Uint8Array(zipped.byteLength);
  copy.set(zipped);
  return new Blob([copy.buffer], { type: "application/zip" });
}

// ---------------------------------------------------------------------------
// Hardened `.zip` Validation & Extraction
// ---------------------------------------------------------------------------

export function assertSafeZipEntryPath(entryName: string): void {
  if (!entryName || typeof entryName !== "string") {
    throw new ZipSecurityError("path_traversal", "Archive contains an empty entry path.");
  }
  if (entryName.includes("\0")) {
    throw new ZipSecurityError(
      "path_traversal",
      `Rejected archive entry containing NUL byte: '${entryName.replace(/\0/g, "\\0")}'.`
    );
  }
  if (/[\x00-\x1f]/.test(entryName)) {
    throw new ZipSecurityError(
      "path_traversal",
      `Rejected archive entry containing control characters: '${entryName}'.`
    );
  }
  if (entryName.includes("\\")) {
    throw new ZipSecurityError(
      "path_traversal",
      `Rejected archive entry containing backslash path separator: '${entryName}'.`
    );
  }
  if (entryName.startsWith("/") || entryName.startsWith("//")) {
    throw new ZipSecurityError(
      "path_traversal",
      `Rejected absolute archive entry path: '${entryName}'.`
    );
  }
  if (/^[A-Za-z]:/.test(entryName)) {
    throw new ZipSecurityError(
      "path_traversal",
      `Rejected Windows drive-letter archive entry path: '${entryName}'.`
    );
  }
  const segments = entryName.split("/");
  for (const seg of segments) {
    if (seg === "..") {
      throw new ZipSecurityError(
        "path_traversal",
        `Rejected path traversal archive entry: '${entryName}'.`
      );
    }
  }
}

function checkCompressionRatio(
  entryName: string,
  uncompressedBytes: number,
  compressedBytes: number
): void {
  if (uncompressedBytes < ZIP_IMPORT_LIMITS.MIN_BYTES_FOR_RATIO_CHECK) {
    return;
  }
  if (compressedBytes <= 0) {
    throw new ZipSecurityError(
      "zip_bomb_ratio",
      `Rejected suspicious archive entry '${entryName}' with zero compressed size.`
    );
  }
  const ratio = uncompressedBytes / compressedBytes;
  if (ratio > ZIP_IMPORT_LIMITS.MAX_COMPRESSION_RATIO) {
    throw new ZipSecurityError(
      "zip_bomb_ratio",
      `Rejected archive entry '${entryName}': compression ratio ${ratio.toFixed(1)}:1 exceeds the ${ZIP_IMPORT_LIMITS.MAX_COMPRESSION_RATIO}:1 zip-bomb limit.`
    );
  }
}

interface ExtractedArchive {
  entries: Map<string, Uint8Array>;
  totalUncompressedBytes: number;
}

function safeExtractZipBytes(zipBytes: Uint8Array): ExtractedArchive {
  if (zipBytes.byteLength === 0) {
    throw new ZipSecurityError("invalid_archive", "Archive is empty.");
  }

  // Pass 1: Pre-flight Central Directory inspection BEFORE decompressing any bytes.
  let fileCount = 0;
  let declaredTotalBytes = 0;
  const compressedSizeByName = new Map<string, number>();

  try {
    unzipSync(zipBytes, {
      filter: (info: UnzipFileInfo) => {
        assertSafeZipEntryPath(info.name);
        fileCount += 1;
        if (fileCount > ZIP_IMPORT_LIMITS.MAX_FILE_COUNT) {
          throw new ZipSecurityError(
            "file_count_exceeded",
            `Archive exceeds the maximum allowed ${ZIP_IMPORT_LIMITS.MAX_FILE_COUNT} files.`
          );
        }

        const isDir = info.name.endsWith("/");
        if (!isDir) {
          declaredTotalBytes += info.originalSize;
          if (declaredTotalBytes > ZIP_IMPORT_LIMITS.MAX_UNCOMPRESSED_BYTES) {
            throw new ZipSecurityError(
              "size_limit_exceeded",
              `Archive uncompressed size exceeds the ${Math.round(ZIP_IMPORT_LIMITS.MAX_UNCOMPRESSED_BYTES / (1024 * 1024))} MB limit.`
            );
          }
          checkCompressionRatio(info.name, info.originalSize, info.size);
          compressedSizeByName.set(info.name, info.size);
        }

        // Return false so Pass 1 never allocates or inflates payload buffers.
        return false;
      },
    });
  } catch (err) {
    if (err instanceof ZipSecurityError) {
      throw err;
    }
    throw new ZipSecurityError(
      "invalid_archive",
      `Invalid or corrupted .zip archive: ${err instanceof Error ? err.message : String(err)}`
    );
  }

  // Pass 2: Streaming decompression enforcing ACTUAL inflated bytes & ratios chunk-by-chunk
  // (defeats malicious archives with forged Central Directory `originalSize` headers).
  const entries = new Map<string, Uint8Array>();
  let actualTotalBytes = 0;
  let actualFileCount = 0;
  let fatalError: Error | null = null;

  const unzipper = new Unzip((file) => {
    if (fatalError) {
      return;
    }
    try {
      assertSafeZipEntryPath(file.name);
      actualFileCount += 1;
      if (actualFileCount > ZIP_IMPORT_LIMITS.MAX_FILE_COUNT) {
        throw new ZipSecurityError(
          "file_count_exceeded",
          `Archive exceeds the maximum allowed ${ZIP_IMPORT_LIMITS.MAX_FILE_COUNT} files.`
        );
      }
      if (file.name.endsWith("/")) {
        return;
      }

      const declaredCompressed = compressedSizeByName.get(file.name) ?? zipBytes.byteLength;
      const chunks: Uint8Array[] = [];
      let entryActualBytes = 0;

      file.ondata = (err, data, final) => {
        if (fatalError) {
          return;
        }
        if (err) {
          fatalError = new ZipSecurityError(
            "invalid_archive",
            `Failed to decompress '${file.name}': ${err.message}`
          );
          return;
        }
        if (data && data.byteLength > 0) {
          entryActualBytes += data.byteLength;
          actualTotalBytes += data.byteLength;

          if (actualTotalBytes > ZIP_IMPORT_LIMITS.MAX_UNCOMPRESSED_BYTES) {
            fatalError = new ZipSecurityError(
              "size_limit_exceeded",
              `Archive actual decompressed size exceeds the ${Math.round(ZIP_IMPORT_LIMITS.MAX_UNCOMPRESSED_BYTES / (1024 * 1024))} MB limit.`
            );
            return;
          }

          try {
            checkCompressionRatio(file.name, entryActualBytes, declaredCompressed);
          } catch (ratioErr) {
            fatalError = ratioErr instanceof Error ? ratioErr : new Error(String(ratioErr));
            return;
          }

          const chunkCopy = new Uint8Array(data.byteLength);
          chunkCopy.set(data);
          chunks.push(chunkCopy);
        }

        if (final && !fatalError) {
          const merged = new Uint8Array(entryActualBytes);
          let offset = 0;
          for (const chunk of chunks) {
            merged.set(chunk, offset);
            offset += chunk.byteLength;
          }
          entries.set(file.name, merged);
        }
      };

      file.start();
    } catch (err) {
      fatalError = err instanceof Error ? err : new Error(String(err));
    }
  });

  unzipper.register(UnzipPassThrough);
  unzipper.register(UnzipInflate);

  try {
    unzipper.push(zipBytes, true);
  } catch (err) {
    if (fatalError) {
      throw fatalError;
    }
    if (err instanceof ZipSecurityError) {
      throw err;
    }
    throw new ZipSecurityError(
      "invalid_archive",
      `Invalid .zip stream: ${err instanceof Error ? err.message : String(err)}`
    );
  }

  if (fatalError) {
    throw fatalError;
  }

  return {
    entries,
    totalUncompressedBytes: actualTotalBytes,
  };
}

function parseManifestFromEntries(entries: Map<string, Uint8Array>): {
  manifest: SerializedArchiveManifest;
  strippedCredentialPaths: string[];
} {
  const manifestBytes = entries.get("manifest/state.json");
  if (!manifestBytes) {
    throw new ZipSecurityError(
      "invalid_archive",
      "Archive is missing required 'manifest/state.json'."
    );
  }

  let rawParsed: unknown;
  try {
    rawParsed = JSON.parse(textDecoder.decode(manifestBytes));
  } catch {
    throw new ZipSecurityError(
      "invalid_archive",
      "Archive 'manifest/state.json' contains invalid JSON."
    );
  }

  if (!rawParsed || typeof rawParsed !== "object") {
    throw new ZipSecurityError("invalid_archive", "Manifest root must be a JSON object.");
  }

  const strippedCredentialPaths: string[] = [];
  const cleaned = stripCredentialFields(
    rawParsed as Record<string, unknown>,
    strippedCredentialPaths
  );

  const schemaVersion = Number(cleaned.schemaVersion);
  if (!Number.isInteger(schemaVersion) || schemaVersion !== ZIP_SCHEMA_VERSION) {
    throw new ZipSecurityError(
      "invalid_archive",
      `Unsupported archive schemaVersion '${String(cleaned.schemaVersion)}' (expected ${ZIP_SCHEMA_VERSION}).`
    );
  }

  const scope = cleaned.scope === "workspace" ? "workspace" : "room";
  const manifest: SerializedArchiveManifest = {
    schemaVersion,
    scope,
    exportedAt: typeof cleaned.exportedAt === "string" ? cleaned.exportedAt : new Date().toISOString(),
    rooms: Array.isArray(cleaned.rooms) ? (cleaned.rooms as Room[]) : [],
    chats: Array.isArray(cleaned.chats) ? (cleaned.chats as Chat[]) : [],
    messages: Array.isArray(cleaned.messages) ? (cleaned.messages as Message[]) : [],
    artifacts: Array.isArray(cleaned.artifacts) ? (cleaned.artifacts as Artifact[]) : [],
    artifactVersions: Array.isArray(cleaned.artifactVersions)
      ? (cleaned.artifactVersions as ArtifactVersion[])
      : [],
    pinnedDocs: Array.isArray(cleaned.pinnedDocs) ? (cleaned.pinnedDocs as PinnedDoc[]) : [],
    personalSkills: Array.isArray(cleaned.personalSkills)
      ? (cleaned.personalSkills as PersonalSkill[])
      : [],
    personalMcpServers: Array.isArray(cleaned.personalMcpServers)
      ? (cleaned.personalMcpServers as PersonalMcpServer[])
      : [],
    artifactVersionPaths:
      cleaned.artifactVersionPaths && typeof cleaned.artifactVersionPaths === "object"
        ? (cleaned.artifactVersionPaths as Record<string, string>)
        : {},
  };

  return { manifest, strippedCredentialPaths };
}

export async function inspectZipArchive(
  file: File | Blob | Uint8Array
): Promise<ZipImportPreview> {
  const bytes = await toUint8Array(file);
  const { entries, totalUncompressedBytes } = safeExtractZipBytes(bytes);
  const { manifest, strippedCredentialPaths } = parseManifestFromEntries(entries);

  const warnings: string[] = [];
  if (strippedCredentialPaths.length > 0) {
    warnings.push(
      `Stripped ${strippedCredentialPaths.length} credential-like field(s) from archive manifest.`
    );
  }
  if (manifest.personalSkills.length > 0) {
    warnings.push(
      `Archive includes ${manifest.personalSkills.length} personal skill(s). Review before enabling.`
    );
  }
  if (manifest.personalMcpServers.length > 0) {
    warnings.push(
      `Archive includes ${manifest.personalMcpServers.length} custom MCP server config(s). Review before enabling.`
    );
  }

  let missingPayloadCount = 0;
  for (const ver of manifest.artifactVersions) {
    const path = manifest.artifactVersionPaths[`${ver.artifactId}:v${ver.version}`];
    if (!path || !entries.has(path)) {
      missingPayloadCount += 1;
    }
  }
  if (missingPayloadCount > 0) {
    warnings.push(`${missingPayloadCount} artifact version payload(s) are missing from the archive.`);
  }

  return {
    scope: manifest.scope,
    schemaVersion: manifest.schemaVersion,
    roomCount: manifest.rooms.length,
    roomNames: manifest.rooms.map((r) => r.name),
    chatCount: manifest.chats.length,
    artifactCount: manifest.artifacts.length,
    pinnedDocCount: manifest.pinnedDocs.length,
    skills: manifest.personalSkills.map((s) => ({
      slug: s.slug,
      name: s.name,
      description: s.description,
    })),
    customMcpServers: manifest.personalMcpServers.map((m) => ({
      id: m.id,
      name: m.name,
      url: m.url,
    })),
    totalUncompressedBytes,
    warnings,
  };
}

export async function importZipArchive(
  repo: WorkspaceRepository,
  searchManager: RoomSearchManager,
  file: File | Blob | Uint8Array,
  options: ZipImportOptions
): Promise<{ importedRoomIds: string[]; importedSkillCount: number; importedMcpCount: number }> {
  const bytes = await toUint8Array(file);
  const { entries } = safeExtractZipBytes(bytes);
  const { manifest } = parseManifestFromEntries(entries);

  // 1. Conditionally import personal skills (only when explicitly approved).
  const importedPersonalSkillOldIds = new Set(manifest.personalSkills.map((s) => s.id));
  const importedPersonalSkillSlugs = new Set(manifest.personalSkills.map((s) => s.slug));
  const skillIdMap = new Map<string, string>();
  let importedSkillCount = 0;

  if (options.enableImportedSkills && manifest.personalSkills.length > 0) {
    const existingSkills = await repo.listPersonalSkills();
    const existingBySlug = new Map(existingSkills.map((s) => [s.slug, s]));
    for (const skill of manifest.personalSkills) {
      const existing = existingBySlug.get(skill.slug);
      const saved = await repo.savePersonalSkill({
        id: existing?.id,
        slug: skill.slug,
        name: skill.name,
        description: skill.description,
        bodyMarkdown: skill.bodyMarkdown,
      });
      skillIdMap.set(skill.id, saved.id);
      importedSkillCount += 1;
    }
  }

  // 2. Conditionally import custom MCP servers (only when explicitly approved).
  const importedMcpOldIds = new Set(manifest.personalMcpServers.map((m) => m.id));
  const mcpIdMap = new Map<string, string>();
  let importedMcpCount = 0;

  if (options.enableImportedMcpServers && manifest.personalMcpServers.length > 0) {
    const existingMcps = await repo.listPersonalMcpServers();
    const existingByUrl = new Map(existingMcps.map((m) => [m.url, m]));
    for (const mcp of manifest.personalMcpServers) {
      const existing = existingByUrl.get(mcp.url);
      const saved = await repo.savePersonalMcpServer({
        id: existing?.id,
        name: mcp.name,
        url: mcp.url,
        authMode: mcp.authMode === "user_bearer" ? "user_bearer" : "none",
      });
      mcpIdMap.set(mcp.id, saved.id);
      importedMcpCount += 1;
    }
  }

  // 3. Import rooms, artifacts (with full version history), pins, chats, and messages.
  const importedRoomIds: string[] = [];

  for (const oldRoom of manifest.rooms) {
    const nextEnabledSkillIds: string[] = [];
    for (const skillRef of oldRoom.enabledSkillIds ?? []) {
      if (importedPersonalSkillOldIds.has(skillRef)) {
        if (options.enableImportedSkills) {
          const mapped = skillIdMap.get(skillRef);
          if (mapped) {
            nextEnabledSkillIds.push(mapped);
          }
        }
      } else if (importedPersonalSkillSlugs.has(skillRef)) {
        if (options.enableImportedSkills) {
          nextEnabledSkillIds.push(skillRef);
        }
      } else {
        // Org skill slug/ID — preserve.
        nextEnabledSkillIds.push(skillRef);
      }
    }

    const nextEnabledMcpIds: string[] = [];
    for (const mcpRef of oldRoom.enabledMcpIds ?? []) {
      if (importedMcpOldIds.has(mcpRef)) {
        if (options.enableImportedMcpServers) {
          const mapped = mcpIdMap.get(mcpRef);
          if (mapped) {
            nextEnabledMcpIds.push(mapped);
          }
        }
      } else {
        // Org catalog MCP ID — preserve.
        nextEnabledMcpIds.push(mcpRef);
      }
    }

    const newRoom = await repo.createRoom({
      name: oldRoom.name,
      description: oldRoom.description,
      systemInstructions: oldRoom.systemInstructions,
      defaultSearchScope: oldRoom.defaultSearchScope ?? [],
      enabledSkillIds: nextEnabledSkillIds,
      enabledMcpIds: nextEnabledMcpIds,
      autoRunPython: Boolean(oldRoom.autoRunPython),
    });
    importedRoomIds.push(newRoom.id);

    // 3a. Restore Artifacts & Versions
    const artifactIdMap = new Map<string, string>();
    const roomArtifacts = manifest.artifacts.filter((a) => a.roomId === oldRoom.id);

    for (const oldArtifact of roomArtifacts) {
      const versions = manifest.artifactVersions
        .filter((v) => v.artifactId === oldArtifact.id)
        .sort((a, b) => a.version - b.version);

      let createdArtifactId: string | undefined;

      for (const ver of versions) {
        const entryPath = manifest.artifactVersionPaths[`${oldArtifact.id}:v${ver.version}`];
        if (!entryPath) {
          continue;
        }
        assertSafeZipEntryPath(entryPath);
        const payload = entries.get(entryPath);
        if (!payload) {
          continue;
        }
        const saved = await repo.saveArtifactVersion({
          roomId: newRoom.id,
          artifactId: createdArtifactId,
          name: oldArtifact.name,
          mimeType: ver.mimeType || oldArtifact.mimeType,
          kind: oldArtifact.kind,
          data: payload,
          changeSummary: ver.changeSummary,
          createdBy: ver.createdBy ?? "import",
          pageCount: ver.pageCount ?? oldArtifact.pageCount,
          isScannedPdf: ver.isScannedPdf ?? oldArtifact.isScannedPdf,
          width: oldArtifact.width,
          height: oldArtifact.height,
        });
        createdArtifactId = saved.artifact.id;
      }

      if (createdArtifactId) {
        artifactIdMap.set(oldArtifact.id, createdArtifactId);
      }
    }

    // 3b. Restore Pinned Docs
    const roomPins = manifest.pinnedDocs.filter((p) => p.roomId === oldRoom.id);
    for (const pin of roomPins) {
      await repo.pinDoc({
        roomId: newRoom.id,
        provider: pin.provider,
        externalDocId: pin.externalDocId,
        title: pin.title,
        sourceType: pin.sourceType,
        canonicalUrl: pin.canonicalUrl,
        excerptSnapshot: pin.excerptSnapshot,
        note: pin.note,
      });
    }

    // 3c. Restore Chats & Messages (remapping artifact references)
    const roomChats = manifest.chats
      .filter((c) => c.roomId === oldRoom.id)
      .sort((a, b) => a.createdAt.localeCompare(b.createdAt));

    for (const oldChat of roomChats) {
      const newChat = await repo.createChat(newRoom.id, oldChat.title, oldChat.modelId);
      const remappedAttached = (oldChat.attachedArtifactIds ?? [])
        .map((id) => artifactIdMap.get(id))
        .filter((id): id is string => Boolean(id));

      if (remappedAttached.length > 0) {
        await repo.updateChat(newChat.id, { attachedArtifactIds: remappedAttached });
      }

      const chatMessages = manifest.messages
        .filter((m) => m.chatId === oldChat.id)
        .sort((a, b) => a.seq - b.seq);

      for (const oldMsg of chatMessages) {
        const remappedCitations = (oldMsg.citations ?? []).map((cit) => {
          if (cit.kind === "artifact" && artifactIdMap.has(cit.externalDocId)) {
            return { ...cit, externalDocId: artifactIdMap.get(cit.externalDocId)! };
          }
          return cit;
        });

        const remappedToolCalls = (oldMsg.toolCalls ?? []).map((tc) => ({
          ...tc,
          producedArtifactIds: tc.producedArtifactIds
            ?.map((id) => artifactIdMap.get(id))
            .filter((id): id is string => Boolean(id)),
        }));

        await repo.appendMessage({
          chatId: newChat.id,
          role: oldMsg.role,
          content: oldMsg.content,
          reasoningContent: oldMsg.reasoningContent,
          model: oldMsg.model,
          ragOnlyMode: oldMsg.ragOnlyMode,
          citations: remappedCitations,
          toolCalls: remappedToolCalls,
          attachedArtifactIds: (oldMsg.attachedArtifactIds ?? [])
            .map((id) => artifactIdMap.get(id))
            .filter((id): id is string => Boolean(id)),
          producedArtifactIds: (oldMsg.producedArtifactIds ?? [])
            .map((id) => artifactIdMap.get(id))
            .filter((id): id is string => Boolean(id)),
          partial: oldMsg.partial,
          errorMessage: oldMsg.errorMessage,
          createdAt: oldMsg.createdAt,
        });
      }
    }

    // 3d. Rebuild local BM25 search index for the imported room.
    await searchManager.rebuildRoomIndex(newRoom.id);
  }

  return {
    importedRoomIds,
    importedSkillCount,
    importedMcpCount,
  };
}
