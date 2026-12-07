/**
 * Unified `.zip` Export & Import (`zipArchive.ts`) built in-browser via `fflate`.
 *
 * Covers single-room sharing (`exportRoomZip`), full-workspace backup
 * (`exportWorkspaceZip`), and standalone open `SKILL.md` skill bundles
 * (`exportSkillBundleZip` / `importSkillBundle`) per TRD §5.3 & §6.3:
 *
 *   Single-room archive:
 *     manifest/state.json                   # schemaVersion: 1 lossless metadata
 *     README.md                             # human-readable room index
 *     chats/01-<slug>.md                    # clean Markdown transcripts with canonical links
 *     artifacts/<name>                      # current version payloads
 *     skills/<skill-slug>/SKILL.md          # open SKILL.md bundle format
 *     skills/<skill-slug>/references/...    # optional references
 *     skills/<skill-slug>/templates/...     # optional templates
 *     skills/<skill-slug>/scripts/...       # optional helper scripts
 *     pins.json                             # provider-neutral pinned docs
 *
 *   Full-workspace archive:
 *     manifest/state.json
 *     README.md
 *     skills/<skill-slug>/SKILL.md (+ references/, templates/, scripts/)
 *     rooms/<room-slug>/README.md
 *     rooms/<room-slug>/chats/01-<slug>.md
 *     rooms/<room-slug>/artifacts/<name>
 *     rooms/<room-slug>/pins.json
 *
 *   Standalone skill bundle archive (`.zip`):
 *     <skill-slug>/SKILL.md
 *     <skill-slug>/references/...
 *     <skill-slug>/templates/...
 *     <skill-slug>/scripts/...
 *
 * Security & Hardening:
 *  - ZERO credentials are ever exported (structurally unreachable + recursively stripped).
 *  - Import strictly rejects path traversal (`../`, `..\\`, leading `/`, Windows drives, NUL bytes,
 *    and hidden dot-segments inside bundled skill files).
 *  - Enforces pre-decompression AND streaming decompressed size cap (250 MB),
 *    file count cap (2000), compression-ratio cap (<= 100:1 zip-bomb guard),
 *    and skill bundle caps (<= 1 MB/file, <= 5 MB/bundle).
 *  - Strips any credential-like fields recursively from imported manifests and SKILL.md frontmatter.
 *  - Respects `enableImportedSkills` and `enableImportedMcpServers` options and explicitly highlights
 *    bundled `scripts/` in `ZipImportPreview`.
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
  PersonalSkillFile,
  PinnedDoc,
  Room,
  WorkspaceRepository,
  ZipImportOptions,
  ZipImportPreview,
} from "../types/contracts";
import { formatChatAsShareableSummary } from "../utils/exportCopy";
import { toUint8Array } from "./cryptoUtils";
import {
  SKILL_FILE_LIMITS,
  validatePersonalSkillRelativePath,
} from "./indexedDbOpfsAdapter";
import type { RoomSearchManager } from "./roomBm25";

export { SKILL_FILE_LIMITS };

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
  scope: "room" | "workspace" | "skill";
  exportedAt: string;
  rooms: Room[];
  chats: Chat[];
  messages: Message[];
  artifacts: Artifact[];
  artifactVersions: ArtifactVersion[];
  pinnedDocs: PinnedDoc[];
  personalSkills: PersonalSkill[];
  personalSkillFiles?: PersonalSkillFile[];
  personalMcpServers: PersonalMcpServer[];
  /** Maps `${artifactId}:v${version}` -> archive entry path. */
  artifactVersionPaths: Record<string, string>;
  /** Maps `${skillId}:${relativePath}` -> archive entry path. */
  skillFilePaths?: Record<string, string>;
}

interface ExtractedSkillFilePayload {
  relativePath: string;
  bytes: Uint8Array;
  mimeType?: string;
  executableInPyodide: boolean;
}

interface ExtractedSkillBundle {
  id: string;
  slug: string;
  name: string;
  description: string;
  bodyMarkdown: string;
  files: ExtractedSkillFilePayload[];
  missingFileCount: number;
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

function uniqueSlug(desired: string, used: Set<string>): string {
  if (!used.has(desired)) {
    used.add(desired);
    return desired;
  }
  let counter = 2;
  while (used.has(`${desired}-${counter}`)) {
    counter += 1;
  }
  const candidate = `${desired}-${counter}`;
  used.add(candidate);
  return candidate;
}

function isExecutablePyodideScript(relativePath: string): boolean {
  return relativePath.startsWith("scripts/") && relativePath.toLowerCase().endsWith(".py");
}

function unquoteYamlScalar(raw: string): string {
  const trimmed = raw.trim();
  if (
    trimmed.length >= 2 &&
    ((trimmed.startsWith('"') && trimmed.endsWith('"')) ||
      (trimmed.startsWith("'") && trimmed.endsWith("'")))
  ) {
    return trimmed
      .slice(1, -1)
      .replace(/\\"/g, '"')
      .replace(/\\\\/g, "\\")
      .trim();
  }
  return trimmed;
}

function parseSkillMarkdownSafe(
  markdown: string,
  strippedCredentialPaths: string[] = [],
  pathPrefix = "skill.frontmatter"
): {
  name?: string;
  slug?: string;
  description?: string;
  body: string;
  hasFrontmatter: boolean;
} {
  const normalized = String(markdown ?? "").replace(/^\uFEFF/, "").replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");

  if (lines.length === 0 || lines[0].trim() !== "---") {
    return { body: normalized.trim(), hasFrontmatter: false };
  }

  let closingIdx = -1;
  for (let i = 1; i < lines.length; i += 1) {
    if (lines[i].trim() === "---") {
      closingIdx = i;
      break;
    }
  }

  if (closingIdx === -1) {
    return { body: normalized.trim(), hasFrontmatter: false };
  }

  const scalars: Record<string, string> = {};
  for (let i = 1; i < closingIdx; i += 1) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#") || /^\s*-\s+/.test(line)) {
      continue;
    }
    const match = /^([a-zA-Z_][a-zA-Z0-9_-]*)\s*:\s*(.*)$/.exec(line);
    if (!match) {
      continue;
    }
    const rawKey = match[1];
    const key = rawKey.toLowerCase();
    if (isCredentialFieldName(rawKey)) {
      strippedCredentialPaths.push(`${pathPrefix}.${rawKey}`);
      continue;
    }
    const rawValue = match[2].trim();
    if (rawValue === "|" || rawValue === ">") {
      continue;
    }
    scalars[key] = unquoteYamlScalar(rawValue);
  }

  const body = lines.slice(closingIdx + 1).join("\n").trim();
  return {
    name: scalars.name || undefined,
    slug: scalars.slug || undefined,
    description: scalars.description || undefined,
    body,
    hasFrontmatter: true,
  };
}

function inferTitleAndDescription(
  body: string,
  fallbackSlug: string
): { name: string; description: string } {
  const lines = body.split(/\r?\n/);
  let heading = "";
  let firstParagraph = "";
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      continue;
    }
    if (!heading && /^#{1,6}\s+/.test(line)) {
      heading = line.replace(/^#{1,6}\s+/, "").trim();
      continue;
    }
    if (!firstParagraph && !line.startsWith("#") && !line.startsWith("```")) {
      firstParagraph = line.slice(0, 180);
      if (heading) {
        break;
      }
    }
  }

  const fallbackName = fallbackSlug
    .split(/[-_]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");

  return {
    name: heading || fallbackName || "Imported Skill",
    description: firstParagraph,
  };
}

function formatSkillMarkdownFile(skill: PersonalSkill): string {
  const parsed = parseSkillMarkdownSafe(skill.bodyMarkdown);
  const body = parsed.hasFrontmatter ? parsed.body : skill.bodyMarkdown.trim();
  const safeName = (skill.name || parsed.name || skill.slug)
    .replace(/\\/g, "\\\\")
    .replace(/"/g, '\\"')
    .replace(/[\r\n]+/g, " ");
  const safeSlug = slugify(skill.slug || parsed.slug || safeName, "skill");
  const safeDesc = (skill.description || parsed.description || "")
    .replace(/\\/g, "\\\\")
    .replace(/"/g, '\\"')
    .replace(/[\r\n]+/g, " ");

  return [
    "---",
    `name: "${safeName}"`,
    `slug: "${safeSlug}"`,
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
  skills: PersonalSkill[],
  skillFileCounts: Map<string, number>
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
      const count = skillFileCounts.get(skill.id) ?? 0;
      const suffix = count > 0 ? ` (${count} bundled file${count === 1 ? "" : "s"})` : "";
      lines.push(`- \`${skill.slug}\` — ${skill.name}: ${skill.description}${suffix}`);
    }
    lines.push("");
  }

  return `${lines.join("\n").trimEnd()}\n`;
}

async function packPersonalSkillsIntoZip(
  repo: WorkspaceRepository,
  skills: PersonalSkill[],
  files: Zippable,
  usedPaths: Set<string>,
  manifest: SerializedArchiveManifest
): Promise<Map<string, number>> {
  const usedSkillDirs = new Set<string>();
  const skillFileCounts = new Map<string, number>();

  manifest.personalSkillFiles = manifest.personalSkillFiles ?? [];
  manifest.skillFilePaths = manifest.skillFilePaths ?? {};

  for (const skill of skills) {
    const dirSlug = uniqueSlug(slugify(skill.slug, "skill"), usedSkillDirs);
    const skillMdPath = uniquePath(`skills/${dirSlug}/SKILL.md`, usedPaths);
    files[skillMdPath] = textEncoder.encode(formatSkillMarkdownFile(skill));

    const bundledFiles = repo.listPersonalSkillFiles
      ? await repo.listPersonalSkillFiles(skill.id)
      : [];
    let packedCount = 0;

    for (const sf of bundledFiles) {
      const canonicalRel = validatePersonalSkillRelativePath(sf.relativePath);
      const blob = repo.readPersonalSkillFileBlob
        ? await repo.readPersonalSkillFileBlob(skill.id, canonicalRel)
        : null;
      if (!blob) {
        continue;
      }
      const entryPath = uniquePath(`skills/${dirSlug}/${canonicalRel}`, usedPaths);
      files[entryPath] = await toUint8Array(blob);

      const cleanMeta: PersonalSkillFile = {
        id: sf.id,
        skillId: sf.skillId,
        relativePath: canonicalRel,
        mimeType: sf.mimeType,
        sha256: sf.sha256,
        sizeBytes: sf.sizeBytes,
        executableInPyodide: isExecutablePyodideScript(canonicalRel),
        updatedAt: sf.updatedAt,
      };
      manifest.personalSkillFiles.push(cleanMeta);
      manifest.skillFilePaths[`${sf.skillId}:${canonicalRel}`] = entryPath;
      packedCount += 1;
    }

    skillFileCounts.set(skill.id, packedCount);
  }

  return skillFileCounts;
}

async function packRoomIntoZip(
  repo: WorkspaceRepository,
  room: Room,
  prefix: string,
  files: Zippable,
  usedPaths: Set<string>,
  manifest: SerializedArchiveManifest,
  roomSkills: PersonalSkill[],
  skillFileCounts: Map<string, number>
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
        manifest.artifactVersionPaths[`${artifact.id}:v${artifact.currentVersion}`] =
          currentFullPath;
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
    buildRoomReadme(room, chatLinks, artifactLinks, pins, roomSkills, skillFileCounts)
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
    personalSkillFiles: [],
    personalMcpServers: roomMcpServers,
    artifactVersionPaths: {},
    skillFilePaths: {},
  };

  const skillFileCounts = await packPersonalSkillsIntoZip(
    repo,
    roomSkills,
    files,
    usedPaths,
    manifest
  );
  await packRoomIntoZip(repo, room, "", files, usedPaths, manifest, roomSkills, skillFileCounts);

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
    personalSkillFiles: [],
    personalMcpServers: allMcpServers,
    artifactVersionPaths: {},
    skillFilePaths: {},
  };

  const skillFileCounts = await packPersonalSkillsIntoZip(
    repo,
    allSkills,
    files,
    usedPaths,
    manifest
  );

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
    const roomSlug = uniqueSlug(slugify(room.name, "room"), usedRoomSlugs);
    const prefix = `rooms/${roomSlug}/`;
    const enabledSkillSet = new Set(room.enabledSkillIds);
    const roomSkills = allSkills.filter(
      (s) => enabledSkillSet.has(s.id) || enabledSkillSet.has(s.slug)
    );
    const counts = await packRoomIntoZip(
      repo,
      room,
      prefix,
      files,
      usedPaths,
      manifest,
      roomSkills,
      skillFileCounts
    );
    roomIndexLines.push(
      `- [${room.name}](./${prefix}README.md) — ${counts.chatCount} chat(s), ${counts.artifactCount} artifact(s), ${counts.pinCount} pin(s)`
    );
  }

  if (allSkills.length > 0) {
    roomIndexLines.push("", "## Personal Skills", "");
    for (const skill of allSkills) {
      const count = skillFileCounts.get(skill.id) ?? 0;
      const suffix = count > 0 ? ` (${count} bundled file${count === 1 ? "" : "s"})` : "";
      roomIndexLines.push(`- \`${skill.slug}\` — ${skill.name}${suffix}`);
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

/**
 * Exports a single Personal Skill and its bundled `references/`, `templates/`,
 * and `scripts/` files as an open-standard `SKILL.md` `.zip` archive (TRD §6.3).
 */
export async function exportSkillBundleZip(
  repo: WorkspaceRepository,
  skillId: string
): Promise<Blob> {
  const skills = await repo.listPersonalSkills();
  const skill =
    skills.find((s) => s.id === skillId) ?? skills.find((s) => s.slug === skillId);
  if (!skill) {
    throw new Error(`Personal skill '${skillId}' not found.`);
  }

  const dirSlug = slugify(skill.slug, "skill");
  const files: Zippable = {};
  const usedPaths = new Set<string>();

  const skillMdPath = uniquePath(`${dirSlug}/SKILL.md`, usedPaths);
  files[skillMdPath] = textEncoder.encode(formatSkillMarkdownFile(skill));

  const bundledFiles = repo.listPersonalSkillFiles
    ? await repo.listPersonalSkillFiles(skill.id)
    : [];

  for (const sf of bundledFiles) {
    const canonicalRel = validatePersonalSkillRelativePath(sf.relativePath);
    const blob = repo.readPersonalSkillFileBlob
      ? await repo.readPersonalSkillFileBlob(skill.id, canonicalRel)
      : null;
    if (!blob) {
      continue;
    }
    const entryPath = uniquePath(`${dirSlug}/${canonicalRel}`, usedPaths);
    files[entryPath] = await toUint8Array(blob);
  }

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

function hasZipMagicHeader(bytes: Uint8Array): boolean {
  if (bytes.byteLength < 4) {
    return false;
  }
  return (
    bytes[0] === 0x50 &&
    bytes[1] === 0x4b &&
    ((bytes[2] === 0x03 && bytes[3] === 0x04) ||
      (bytes[2] === 0x05 && bytes[3] === 0x06) ||
      (bytes[2] === 0x07 && bytes[3] === 0x08))
  );
}

function isLikelyStandaloneMarkdown(file: File | Blob | Uint8Array, bytes: Uint8Array): boolean {
  if (hasZipMagicHeader(bytes)) {
    return false;
  }
  const fileName =
    typeof File !== "undefined" && file instanceof File ? file.name.toLowerCase() : "";
  if (fileName.endsWith(".zip")) {
    return false;
  }
  if (bytes.includes(0)) {
    return false;
  }
  if (fileName.endsWith(".md") || fileName.endsWith(".markdown")) {
    return true;
  }
  // For Blob / Uint8Array without a filename, detect clean SKILL.md frontmatter or Markdown heading.
  const previewText = textDecoder.decode(bytes.subarray(0, Math.min(bytes.byteLength, 256))).replace(/^\uFEFF/, "").trimStart();
  return previewText.startsWith("---\n") || previewText.startsWith("---\r\n") || /^#{1,6}\s+\S/.test(previewText);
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

function validateSkillBundlePathOrThrow(relativePath: string): string {
  try {
    return validatePersonalSkillRelativePath(relativePath);
  } catch (err) {
    throw new ZipSecurityError(
      "path_traversal",
      err instanceof Error ? err.message : `Invalid skill file path '${relativePath}'.`
    );
  }
}

function assertSkillFileCaps(
  slug: string,
  files: ExtractedSkillFilePayload[]
): void {
  let totalBytes = 0;
  for (const f of files) {
    if (f.bytes.byteLength > SKILL_FILE_LIMITS.MAX_FILE_BYTES) {
      throw new ZipSecurityError(
        "size_limit_exceeded",
        `Bundled skill file '${slug}/${f.relativePath}' (${f.bytes.byteLength} bytes) exceeds the 1 MB per-file limit.`
      );
    }
    totalBytes += f.bytes.byteLength;
  }
  if (totalBytes > SKILL_FILE_LIMITS.MAX_BUNDLE_BYTES) {
    throw new ZipSecurityError(
      "size_limit_exceeded",
      `Skill bundle '${slug}' total bundled file size (${totalBytes} bytes) exceeds the 5 MB per-skill limit.`
    );
  }
}

function parseStandaloneMarkdownSkill(
  file: File | Blob | Uint8Array,
  bytes: Uint8Array,
  strippedCredentialPaths: string[]
): ExtractedSkillBundle {
  if (bytes.byteLength === 0) {
    throw new ZipSecurityError("invalid_archive", "Skill markdown file is empty.");
  }
  if (bytes.byteLength > SKILL_FILE_LIMITS.MAX_FILE_BYTES) {
    throw new ZipSecurityError(
      "size_limit_exceeded",
      `Skill markdown file (${bytes.byteLength} bytes) exceeds the 1 MB per-file limit.`
    );
  }
  if (bytes.includes(0)) {
    throw new ZipSecurityError("invalid_archive", "Skill markdown file contains binary NUL bytes.");
  }

  const rawText = textDecoder.decode(bytes);
  const parsed = parseSkillMarkdownSafe(rawText, strippedCredentialPaths, "SKILL.md");

  let filenameStem = "";
  if (typeof File !== "undefined" && file instanceof File && file.name) {
    const base = file.name.split(/[\\/]/).pop() ?? file.name;
    filenameStem = base.replace(/\.skill\.md$/i, "").replace(/\.(?:md|markdown)$/i, "");
    if (filenameStem.toLowerCase() === "skill") {
      filenameStem = "";
    }
  }

  const inferred = inferTitleAndDescription(parsed.body, filenameStem || parsed.slug || "imported-skill");
  const slug = slugify(parsed.slug || filenameStem || parsed.name || inferred.name, "imported-skill");
  const name = (parsed.name || inferred.name || slug).trim();
  const description = (parsed.description || inferred.description || "").trim();

  return {
    id: `standalone:${slug}`,
    slug,
    name,
    description,
    bodyMarkdown: parsed.hasFrontmatter ? parsed.body : rawText.trim(),
    files: [],
    missingFileCount: 0,
  };
}

function discoverSkillsFromZipEntries(
  entries: Map<string, Uint8Array>,
  strippedCredentialPaths: string[],
  options: { onlyUnderSkillsDir?: boolean } = {}
): ExtractedSkillBundle[] {
  const sortedNames = Array.from(entries.keys())
    .filter((name) => !name.startsWith("__MACOSX/"))
    .sort((a, b) => a.localeCompare(b));

  interface DiscoveredRoot {
    prefix: string;
    dirSlugHint: string;
    skillMdEntry: string;
  }

  const roots: DiscoveredRoot[] = [];
  const legacySingleFiles: Array<{ entry: string; slugHint: string }> = [];

  for (const name of sortedNames) {
    const segments = name.split("/");
    if (!options.onlyUnderSkillsDir && segments.length === 1 && segments[0] === "SKILL.md") {
      roots.push({ prefix: "", dirSlugHint: "", skillMdEntry: name });
    } else if (
      segments.length === 3 &&
      segments[0] === "skills" &&
      segments[2] === "SKILL.md" &&
      !segments[1].startsWith(".")
    ) {
      roots.push({
        prefix: `skills/${segments[1]}/`,
        dirSlugHint: segments[1],
        skillMdEntry: name,
      });
    } else if (
      !options.onlyUnderSkillsDir &&
      segments.length === 2 &&
      segments[1] === "SKILL.md" &&
      segments[0] !== "skills" &&
      !segments[0].startsWith(".")
    ) {
      roots.push({
        prefix: `${segments[0]}/`,
        dirSlugHint: segments[0],
        skillMdEntry: name,
      });
    } else {
      const legacyMatch = options.onlyUnderSkillsDir
        ? /^skills\/([^/]+)\.SKILL\.md$/i.exec(name)
        : /^(?:skills\/)?([^/]+)\.SKILL\.md$/i.exec(name);
      if (legacyMatch && !legacyMatch[1].startsWith(".")) {
        legacySingleFiles.push({ entry: name, slugHint: legacyMatch[1] });
      }
    }
  }

  const bundles: ExtractedSkillBundle[] = [];
  const seenSlugs = new Set<string>();

  for (const root of roots) {
    const mdBytes = entries.get(root.skillMdEntry);
    if (!mdBytes) {
      continue;
    }
    if (mdBytes.byteLength > SKILL_FILE_LIMITS.MAX_FILE_BYTES) {
      throw new ZipSecurityError(
        "size_limit_exceeded",
        `'${root.skillMdEntry}' (${mdBytes.byteLength} bytes) exceeds the 1 MB per-file limit.`
      );
    }

    const rawText = textDecoder.decode(mdBytes);
    const parsed = parseSkillMarkdownSafe(rawText, strippedCredentialPaths, root.skillMdEntry);
    const inferred = inferTitleAndDescription(parsed.body, root.dirSlugHint || "imported-skill");
    const slug = slugify(
      parsed.slug || root.dirSlugHint || parsed.name || inferred.name,
      "imported-skill"
    );
    const name = (parsed.name || inferred.name || slug).trim();
    const description = (parsed.description || inferred.description || "").trim();

    const bundledFiles: ExtractedSkillFilePayload[] = [];
    for (const entryName of sortedNames) {
      if (entryName === root.skillMdEntry) {
        continue;
      }
      if (root.prefix) {
        if (!entryName.startsWith(root.prefix)) {
          continue;
        }
      } else {
        // Root-level bundle: ignore unrelated non-skill metadata files like README.md/LICENSE if present,
        // while strictly validating everything else.
        if (entryName === "README.md" || entryName === "LICENSE" || entryName === "LICENSE.txt") {
          continue;
        }
      }

      const relRaw = root.prefix ? entryName.slice(root.prefix.length) : entryName;
      if (!relRaw || relRaw === "README.md") {
        continue;
      }

      const canonicalRel = validateSkillBundlePathOrThrow(relRaw);
      const fileBytes = entries.get(entryName)!;
      bundledFiles.push({
        relativePath: canonicalRel,
        bytes: fileBytes,
        executableInPyodide: isExecutablePyodideScript(canonicalRel),
      });
    }

    bundledFiles.sort((a, b) => a.relativePath.localeCompare(b.relativePath));
    assertSkillFileCaps(slug, bundledFiles);

    seenSlugs.add(slug);
    bundles.push({
      id: `discovered:${slug}`,
      slug,
      name,
      description,
      bodyMarkdown: parsed.hasFrontmatter ? parsed.body : rawText.trim(),
      files: bundledFiles,
      missingFileCount: 0,
    });
  }

  for (const legacy of legacySingleFiles) {
    const mdBytes = entries.get(legacy.entry);
    if (!mdBytes) {
      continue;
    }
    if (mdBytes.byteLength > SKILL_FILE_LIMITS.MAX_FILE_BYTES) {
      throw new ZipSecurityError(
        "size_limit_exceeded",
        `'${legacy.entry}' (${mdBytes.byteLength} bytes) exceeds the 1 MB per-file limit.`
      );
    }
    const rawText = textDecoder.decode(mdBytes);
    const parsed = parseSkillMarkdownSafe(rawText, strippedCredentialPaths, legacy.entry);
    const inferred = inferTitleAndDescription(parsed.body, legacy.slugHint);
    const slug = slugify(parsed.slug || legacy.slugHint || parsed.name || inferred.name, "skill");
    if (seenSlugs.has(slug)) {
      continue;
    }
    seenSlugs.add(slug);
    bundles.push({
      id: `legacy:${slug}`,
      slug,
      name: (parsed.name || inferred.name || slug).trim(),
      description: (parsed.description || inferred.description || "").trim(),
      bodyMarkdown: parsed.hasFrontmatter ? parsed.body : rawText.trim(),
      files: [],
      missingFileCount: 0,
    });
  }

  return bundles;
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

  const scope: "room" | "workspace" | "skill" =
    cleaned.scope === "workspace"
      ? "workspace"
      : cleaned.scope === "skill"
        ? "skill"
        : "room";

  const manifest: SerializedArchiveManifest = {
    schemaVersion,
    scope,
    exportedAt:
      typeof cleaned.exportedAt === "string" ? cleaned.exportedAt : new Date().toISOString(),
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
    personalSkillFiles: Array.isArray(cleaned.personalSkillFiles)
      ? (cleaned.personalSkillFiles as PersonalSkillFile[])
      : [],
    personalMcpServers: Array.isArray(cleaned.personalMcpServers)
      ? (cleaned.personalMcpServers as PersonalMcpServer[])
      : [],
    artifactVersionPaths:
      cleaned.artifactVersionPaths && typeof cleaned.artifactVersionPaths === "object"
        ? (cleaned.artifactVersionPaths as Record<string, string>)
        : {},
    skillFilePaths:
      cleaned.skillFilePaths && typeof cleaned.skillFilePaths === "object"
        ? (cleaned.skillFilePaths as Record<string, string>)
        : {},
  };

  return { manifest, strippedCredentialPaths };
}

function resolveSkillsFromManifestAndEntries(
  manifest: SerializedArchiveManifest,
  entries: Map<string, Uint8Array>,
  strippedCredentialPaths: string[]
): ExtractedSkillBundle[] {
  const discoveredOnDisk = discoverSkillsFromZipEntries(entries, strippedCredentialPaths, {
    onlyUnderSkillsDir: true,
  });
  const discoveredBySlug = new Map(discoveredOnDisk.map((s) => [s.slug, s]));
  const usedSlugs = new Set<string>();
  const resolved: ExtractedSkillBundle[] = [];

  for (const skill of manifest.personalSkills) {
    const cleanSlug = slugify(skill.slug, "skill");
    usedSlugs.add(cleanSlug);
    usedSlugs.add(skill.slug);

    // Strip any credential frontmatter embedded inside bodyMarkdown.
    const parsedBody = parseSkillMarkdownSafe(
      skill.bodyMarkdown,
      strippedCredentialPaths,
      `personalSkills.${skill.slug}`
    );

    const fileMap = new Map<string, ExtractedSkillFilePayload>();
    let missingFileCount = 0;

    // 1. Metadata entries from manifest.personalSkillFiles
    const metaFiles = (manifest.personalSkillFiles ?? []).filter((f) => f.skillId === skill.id);
    for (const meta of metaFiles) {
      const canonicalRel = validateSkillBundlePathOrThrow(meta.relativePath);
      const mappedPath =
        manifest.skillFilePaths?.[`${skill.id}:${canonicalRel}`] ??
        manifest.skillFilePaths?.[`${skill.id}:${meta.relativePath}`];

      let entryBytes: Uint8Array | undefined;
      if (mappedPath) {
        assertSafeZipEntryPath(mappedPath);
        entryBytes = entries.get(mappedPath);
      }
      if (!entryBytes) {
        entryBytes =
          entries.get(`skills/${cleanSlug}/${canonicalRel}`) ??
          entries.get(`skills/${skill.slug}/${canonicalRel}`);
      }

      if (entryBytes) {
        fileMap.set(canonicalRel, {
          relativePath: canonicalRel,
          bytes: entryBytes,
          mimeType: meta.mimeType,
          executableInPyodide: isExecutablePyodideScript(canonicalRel),
        });
      } else {
        missingFileCount += 1;
      }
    }

    // 2. Also pick up any files physically present under skills/<slug>/ in the archive
    const diskMatch = discoveredBySlug.get(cleanSlug) ?? discoveredBySlug.get(skill.slug);
    if (diskMatch) {
      for (const diskFile of diskMatch.files) {
        if (!fileMap.has(diskFile.relativePath)) {
          fileMap.set(diskFile.relativePath, diskFile);
        }
      }
    } else {
      const candidatePrefixes = Array.from(
        new Set([`skills/${cleanSlug}/`, `skills/${skill.slug}/`])
      );
      for (const [entryName, entryBytes] of entries.entries()) {
        const matchedPrefix = candidatePrefixes.find((p) => entryName.startsWith(p));
        if (!matchedPrefix) {
          continue;
        }
        const relRaw = entryName.slice(matchedPrefix.length);
        if (!relRaw || relRaw === "SKILL.md" || relRaw === "README.md") {
          continue;
        }
        const canonicalRel = validateSkillBundlePathOrThrow(relRaw);
        if (!fileMap.has(canonicalRel)) {
          fileMap.set(canonicalRel, {
            relativePath: canonicalRel,
            bytes: entryBytes,
            executableInPyodide: isExecutablePyodideScript(canonicalRel),
          });
        }
      }
    }

    const files = Array.from(fileMap.values()).sort((a, b) =>
      a.relativePath.localeCompare(b.relativePath)
    );
    assertSkillFileCaps(skill.slug, files);

    resolved.push({
      id: skill.id,
      slug: skill.slug,
      name: skill.name,
      description: skill.description,
      bodyMarkdown: parsedBody.hasFrontmatter ? parsedBody.body : skill.bodyMarkdown,
      files,
      missingFileCount,
    });
  }

  // 3. Backwards compatibility: include any legacy `skills/<slug>.SKILL.md` or `skills/<slug>/SKILL.md`
  //    not listed in manifest.personalSkills.
  for (const extra of discoveredOnDisk) {
    if (!usedSlugs.has(extra.slug)) {
      resolved.push(extra);
    }
  }

  return resolved;
}

interface ParsedArchivePayload {
  scope: "room" | "workspace" | "skill";
  schemaVersion: number;
  manifest: SerializedArchiveManifest | null;
  entries: Map<string, Uint8Array>;
  skills: ExtractedSkillBundle[];
  strippedCredentialPaths: string[];
  totalUncompressedBytes: number;
}

async function parseArchiveOrSkillFile(
  file: File | Blob | Uint8Array
): Promise<ParsedArchivePayload> {
  const bytes = await toUint8Array(file);
  if (bytes.byteLength === 0) {
    throw new ZipSecurityError("invalid_archive", "Archive is empty.");
  }

  // Support standalone `.md` (`SKILL.md`) files cleanly!
  if (isLikelyStandaloneMarkdown(file, bytes)) {
    const strippedCredentialPaths: string[] = [];
    const skill = parseStandaloneMarkdownSkill(file, bytes, strippedCredentialPaths);
    return {
      scope: "skill",
      schemaVersion: ZIP_SCHEMA_VERSION,
      manifest: null,
      entries: new Map(),
      skills: [skill],
      strippedCredentialPaths,
      totalUncompressedBytes: bytes.byteLength,
    };
  }

  const { entries, totalUncompressedBytes } = safeExtractZipBytes(bytes);

  if (entries.has("manifest/state.json")) {
    const { manifest, strippedCredentialPaths } = parseManifestFromEntries(entries);
    const skills = resolveSkillsFromManifestAndEntries(manifest, entries, strippedCredentialPaths);
    return {
      scope: manifest.scope,
      schemaVersion: manifest.schemaVersion,
      manifest,
      entries,
      skills,
      strippedCredentialPaths,
      totalUncompressedBytes,
    };
  }

  // Standalone open-standard `SKILL.md` `.zip` bundle (no `manifest/state.json`)
  const strippedCredentialPaths: string[] = [];
  const skills = discoverSkillsFromZipEntries(entries, strippedCredentialPaths, {
    onlyUnderSkillsDir: false,
  });
  if (skills.length === 0) {
    throw new ZipSecurityError(
      "invalid_archive",
      "Archive is missing 'manifest/state.json' and does not contain a valid SKILL.md bundle."
    );
  }

  return {
    scope: "skill",
    schemaVersion: ZIP_SCHEMA_VERSION,
    manifest: null,
    entries,
    skills,
    strippedCredentialPaths,
    totalUncompressedBytes,
  };
}

function buildSkillPreviewEntries(skills: ExtractedSkillBundle[]): ZipImportPreview["skills"] {
  return skills.map((s) => {
    const bundledScripts = s.files
      .filter((f) => f.relativePath.startsWith("scripts/"))
      .map((f) => ({
        relativePath: f.relativePath,
        executableInPyodide: f.executableInPyodide,
      }));
    return {
      slug: s.slug,
      name: s.name,
      description: s.description,
      fileCount: s.files.length,
      bundledScripts,
    };
  });
}

export async function inspectZipArchive(
  file: File | Blob | Uint8Array
): Promise<ZipImportPreview> {
  const parsed = await parseArchiveOrSkillFile(file);
  const { manifest, entries, skills, strippedCredentialPaths, totalUncompressedBytes } = parsed;

  const warnings: string[] = [];
  if (strippedCredentialPaths.length > 0) {
    warnings.push(
      `Stripped ${strippedCredentialPaths.length} credential-like field(s) from archive.`
    );
  }
  if (skills.length > 0) {
    warnings.push(
      `Archive includes ${skills.length} personal skill(s). Review before enabling.`
    );
  }

  const skillPreviews = buildSkillPreviewEntries(skills);
  const allBundledScripts = skillPreviews.flatMap((s) =>
    (s.bundledScripts ?? []).map((script) => ({
      skillSlug: s.slug,
      ...script,
    }))
  );
  if (allBundledScripts.length > 0) {
    const pyCount = allBundledScripts.filter((s) => s.executableInPyodide).length;
    const unsupportedCount = allBundledScripts.length - pyCount;
    const parts: string[] = [];
    if (pyCount > 0) {
      parts.push(`${pyCount} Python script(s) for Pyodide`);
    }
    if (unsupportedCount > 0) {
      parts.push(`${unsupportedCount} non-Python/shell script(s) not executable in v1 Pyodide`);
    }
    warnings.push(
      `Archive includes ${allBundledScripts.length} bundled script(s) under scripts/ (${parts.join(", ")}). Scripts never auto-execute on import; review carefully before enabling.`
    );
  }

  const missingSkillFileCount = skills.reduce((sum, s) => sum + s.missingFileCount, 0);
  if (missingSkillFileCount > 0) {
    warnings.push(
      `${missingSkillFileCount} bundled skill file payload(s) are missing from the archive.`
    );
  }

  if (manifest && manifest.personalMcpServers.length > 0) {
    warnings.push(
      `Archive includes ${manifest.personalMcpServers.length} custom MCP server config(s). Review before enabling.`
    );
  }

  if (manifest) {
    let missingPayloadCount = 0;
    for (const ver of manifest.artifactVersions) {
      const path = manifest.artifactVersionPaths[`${ver.artifactId}:v${ver.version}`];
      if (!path || !entries.has(path)) {
        missingPayloadCount += 1;
      }
    }
    if (missingPayloadCount > 0) {
      warnings.push(
        `${missingPayloadCount} artifact version payload(s) are missing from the archive.`
      );
    }
  }

  return {
    scope: parsed.scope,
    schemaVersion: parsed.schemaVersion,
    roomCount: manifest?.rooms.length ?? 0,
    roomNames: manifest?.rooms.map((r) => r.name) ?? [],
    chatCount: manifest?.chats.length ?? 0,
    artifactCount: manifest?.artifacts.length ?? 0,
    pinnedDocCount: manifest?.pinnedDocs.length ?? 0,
    skills: skillPreviews,
    customMcpServers:
      manifest?.personalMcpServers.map((m) => ({
        id: m.id,
        name: m.name,
        url: m.url,
      })) ?? [],
    totalUncompressedBytes,
    warnings,
  };
}

async function persistExtractedSkillBundle(
  repo: WorkspaceRepository,
  bundle: ExtractedSkillBundle,
  existingBySlug: Map<string, PersonalSkill>
): Promise<{ skill: PersonalSkill; files: PersonalSkillFile[] }> {
  // Pre-validate all file paths & bundle size caps before mutating repository state.
  for (const file of bundle.files) {
    validateSkillBundlePathOrThrow(file.relativePath);
  }
  assertSkillFileCaps(bundle.slug, bundle.files);

  const existing =
    existingBySlug.get(bundle.slug.toLowerCase()) ??
    existingBySlug.get(slugify(bundle.slug, "skill"));

  const savedSkill = await repo.savePersonalSkill({
    id: existing?.id,
    slug: bundle.slug,
    name: bundle.name,
    description: bundle.description,
    bodyMarkdown: bundle.bodyMarkdown,
  });
  existingBySlug.set(savedSkill.slug.toLowerCase(), savedSkill);

  // If replacing an existing skill, remove stale bundled files not present in the new bundle
  // so old files never linger or push the bundle over the 5 MB cap.
  if (existing && repo.listPersonalSkillFiles && repo.deletePersonalSkillFile) {
    const incomingPaths = new Set(bundle.files.map((f) => f.relativePath));
    const currentFiles = await repo.listPersonalSkillFiles(savedSkill.id);
    for (const oldFile of currentFiles) {
      if (!incomingPaths.has(oldFile.relativePath)) {
        await repo.deletePersonalSkillFile(savedSkill.id, oldFile.relativePath);
      }
    }
  }

  const savedFiles: PersonalSkillFile[] = [];
  if (repo.savePersonalSkillFile) {
    for (const file of bundle.files) {
      const saved = await repo.savePersonalSkillFile({
        skillId: savedSkill.id,
        relativePath: file.relativePath,
        mimeType: file.mimeType,
        data: file.bytes,
      });
      savedFiles.push(saved);
    }
  }

  savedFiles.sort((a, b) => a.relativePath.localeCompare(b.relativePath));
  return { skill: savedSkill, files: savedFiles };
}

/**
 * Imports a standalone `SKILL.md` file or open-standard skill bundle `.zip`
 * into `WorkspaceRepository` (enforcing traversal, zip-bomb, 1 MB/file & 5 MB/bundle caps,
 * and credential stripping).
 */
export async function importSkillBundle(
  repo: WorkspaceRepository,
  file: File | Blob | Uint8Array
): Promise<{ skill: PersonalSkill; files: PersonalSkillFile[] }> {
  const parsed = await parseArchiveOrSkillFile(file);
  if (parsed.skills.length === 0) {
    throw new ZipSecurityError(
      "invalid_archive",
      "Skill bundle does not contain a valid SKILL.md definition."
    );
  }
  if (parsed.skills.length > 1) {
    throw new ZipSecurityError(
      "invalid_archive",
      `Expected a single skill bundle, but archive contains ${parsed.skills.length} skills.`
    );
  }

  const existingSkills = await repo.listPersonalSkills();
  const existingBySlug = new Map(existingSkills.map((s) => [s.slug.toLowerCase(), s]));
  return persistExtractedSkillBundle(repo, parsed.skills[0], existingBySlug);
}

export async function importZipArchive(
  repo: WorkspaceRepository,
  searchManager: RoomSearchManager,
  file: File | Blob | Uint8Array,
  options: ZipImportOptions
): Promise<{ importedRoomIds: string[]; importedSkillCount: number; importedMcpCount: number }> {
  const parsed = await parseArchiveOrSkillFile(file);
  const { manifest, entries, skills } = parsed;

  // 1. Conditionally import personal skills + bundled files (only when explicitly approved).
  const importedPersonalSkillOldIds = new Set(skills.map((s) => s.id));
  const importedPersonalSkillSlugs = new Set(skills.map((s) => s.slug));
  const skillIdMap = new Map<string, string>();
  let importedSkillCount = 0;

  if (options.enableImportedSkills && skills.length > 0) {
    const existingSkills = await repo.listPersonalSkills();
    const existingBySlug = new Map(existingSkills.map((s) => [s.slug.toLowerCase(), s]));
    for (const skillBundle of skills) {
      const { skill: saved } = await persistExtractedSkillBundle(
        repo,
        skillBundle,
        existingBySlug
      );
      skillIdMap.set(skillBundle.id, saved.id);
      importedSkillCount += 1;
    }
  }

  // Standalone skill archive / `.md` import has no rooms or MCP servers.
  if (!manifest) {
    return {
      importedRoomIds: [],
      importedSkillCount,
      importedMcpCount: 0,
    };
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
