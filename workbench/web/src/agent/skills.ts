/**
 * Progressive-disclosure SKILL.md parser, canonical path validator,
 * deterministic `/skill-name` trigger parser, lazy bundle loader, and
 * bundled file reader (TRD §6.2 & §6.3).
 *
 * Security & token-budget contract:
 * - `buildSkillIndexPrompt` ONLY exposes `name`, `slug`, and single-line `description`
 *   in the system prompt — NEVER full skill bodies!
 * - Full skill instructions + bundled file manifest are loaded lazily on demand via
 *   `load_skill(slug)` or deterministically via `/skill-name` composer triggers.
 * - `validateSkillRelativePath` enforces strict canonical relative paths (`SKILL.md`,
 *   `references/...`, `templates/...`, `scripts/...`), rejecting traversal (`..`),
 *   absolute/drive paths, backslashes, NUL/control bytes, and hidden dot-segments.
 */

import type {
  GatewayClientInterface,
  OrgSkill,
  PersonalSkill,
  WorkspaceRepository,
} from "../types/contracts";

export interface ParsedSkillFrontmatter {
  name?: string;
  slug?: string;
  description?: string;
  body: string;
}

export interface ResolvedSkill {
  slug: string;
  name: string;
  description: string;
  bodyMarkdown: string;
  scope: "org" | "personal";
}

export interface SkillBundleFileEntry {
  relativePath: string;
  mimeType: string;
  sizeBytes: number;
  executableInPyodide: boolean;
  unsupportedScript: boolean;
}

export interface LoadedSkillBundle extends ResolvedSkill {
  skillId?: string;
  files: SkillBundleFileEntry[];
}

export interface SkillBundleLoadDeps {
  orgSkills: OrgSkill[];
  personalSkills: PersonalSkill[];
  repo?: WorkspaceRepository;
  gateway?: GatewayClientInterface;
  signal?: AbortSignal;
}

export interface ReadSkillFileResult {
  slug: string;
  relativePath: string;
  scope: "org" | "personal";
  text: string;
  contentType: string;
  sizeBytes: number;
}

const ALLOWED_SKILL_DIRS = new Set(["references", "templates", "scripts"]);
const SLASH_SKILL_TRIGGER_REGEX =
  /(?:^|[\s(\[{])\/([a-z0-9][a-z0-9_-]{0,63})(?=$|[\s,;:!?)\]}]|(?:\.(?=$|\s)))/gi;

const utf8Encoder = new TextEncoder();

function unquoteYamlScalar(raw: string): string {
  const trimmed = raw.trim();
  if (
    trimmed.length >= 2 &&
    ((trimmed.startsWith('"') && trimmed.endsWith('"')) ||
      (trimmed.startsWith("'") && trimmed.endsWith("'")))
  ) {
    return trimmed.slice(1, -1).trim();
  }
  return trimmed;
}

function sanitizeSingleLine(text: string): string {
  return String(text ?? "")
    .replace(/[\r\n\u0000-\u001f\u007f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function inferSkillFileMime(relativePath: string): string {
  const lower = relativePath.toLowerCase();
  if (lower.endsWith(".md") || lower.endsWith(".markdown")) return "text/markdown";
  if (lower.endsWith(".py")) return "text/x-python";
  if (lower.endsWith(".json")) return "application/json";
  if (lower.endsWith(".yaml") || lower.endsWith(".yml")) return "application/yaml";
  if (lower.endsWith(".csv")) return "text/csv";
  if (lower.endsWith(".html") || lower.endsWith(".htm")) return "text/html";
  if (lower.endsWith(".sh") || lower.endsWith(".bash")) return "application/x-sh";
  if (lower.endsWith(".txt")) return "text/plain";
  return "text/plain";
}

/**
 * Strictly validates a canonical skill bundle relative path.
 *
 * Allowed targets:
 * - `SKILL.md`
 * - `references/<...>`
 * - `templates/<...>`
 * - `scripts/<...>`
 *
 * Rejects `..`, leading/trailing `/`, backslashes (`\`), NUL/control bytes,
 * Windows drive letters, percent-encoded traversal, empty segments, and hidden
 * dot-segments (e.g. `.git`, `.env`).
 */
export function validateSkillRelativePath(relativePath: string): string {
  if (typeof relativePath !== "string") {
    throw new Error("Skill file path must be a string.");
  }
  const trimmed = relativePath.trim();
  if (!trimmed) {
    throw new Error("Skill file path must not be empty.");
  }
  if (trimmed.includes("\\")) {
    throw new Error(`Invalid skill file path "${relativePath}": backslashes are not allowed.`);
  }
  if (/[\u0000-\u001f\u007f]/.test(trimmed)) {
    throw new Error(`Invalid skill file path "${relativePath}": control or NUL characters are not allowed.`);
  }
  if (trimmed.startsWith("/") || trimmed.endsWith("/")) {
    throw new Error(`Invalid skill file path "${relativePath}": leading or trailing slashes are not allowed.`);
  }
  if (/^[a-zA-Z]:/.test(trimmed)) {
    throw new Error(`Invalid skill file path "${relativePath}": drive-letter paths are not allowed.`);
  }

  const segments = trimmed.split("/");
  for (const segment of segments) {
    if (!segment) {
      throw new Error(`Invalid skill file path "${relativePath}": empty path segments are not allowed.`);
    }
    if (segment === "." || segment === ".." || segment.startsWith(".")) {
      throw new Error(
        `Invalid skill file path "${relativePath}": traversal and hidden dot-segments are not allowed.`
      );
    }
    const lowerSeg = segment.toLowerCase();
    if (lowerSeg.includes("%2e") || lowerSeg.includes("%2f") || lowerSeg.includes("%5c") || lowerSeg.includes("%00")) {
      throw new Error(`Invalid skill file path "${relativePath}": percent-encoded traversal is not allowed.`);
    }
    try {
      const decoded = decodeURIComponent(segment);
      if (
        decoded === "." ||
        decoded === ".." ||
        decoded.startsWith(".") ||
        decoded.includes("/") ||
        decoded.includes("\\") ||
        /[\u0000-\u001f\u007f]/.test(decoded)
      ) {
        throw new Error(`Invalid skill file path "${relativePath}": decoded segment contains unsafe traversal.`);
      }
    } catch (err) {
      if (err instanceof Error && err.message.startsWith("Invalid skill file path")) {
        throw err;
      }
      // Malformed percent sequence -> reject defensively
      throw new Error(`Invalid skill file path "${relativePath}": malformed percent encoding.`);
    }
  }

  if (segments.length === 1 && segments[0] === "SKILL.md") {
    return "SKILL.md";
  }

  if (segments.length >= 2 && ALLOWED_SKILL_DIRS.has(segments[0])) {
    return segments.join("/");
  }

  throw new Error(
    `Invalid skill file path "${relativePath}": must be "SKILL.md" or under references/, templates/, or scripts/.`
  );
}

/**
 * Returns `true` ONLY for valid canonical pure-Python scripts under `scripts/`
 * (`scripts/*.py`, including nested `scripts/.../*.py`) executable in Pyodide.
 */
export function isPyodideExecutableScript(relativePath: string): boolean {
  try {
    const canonical = validateSkillRelativePath(relativePath);
    return canonical.startsWith("scripts/") && canonical.toLowerCase().endsWith(".py");
  } catch {
    return false;
  }
}

/**
 * Returns `true` for valid canonical files under `scripts/` that are NOT `.py`
 * (e.g. `.sh`, `.bash`, compiled binaries, or CLI wrappers unsupported in v1 Pyodide).
 */
export function isUnsupportedShellOrBinaryScript(relativePath: string): boolean {
  try {
    const canonical = validateSkillRelativePath(relativePath);
    return canonical.startsWith("scripts/") && !canonical.toLowerCase().endsWith(".py");
  } catch {
    return false;
  }
}

/**
 * Deterministically parses `/skill-name` triggers from a user prompt.
 *
 * Matches triggers at start-of-string, after whitespace, or after opening
 * delimiters (`(`, `[`, `{`), followed by end-of-string, whitespace, or sentence
 * punctuation — deduplicated in order of appearance and normalized to lowercase.
 * Explicitly ignores URLs (`https://host/foo`) and file paths (`/workspace/inputs/a.csv`,
 * `/etc/passwd`, `/report.csv`, `/gw/catalog`).
 */
export function extractSlashSkillTriggers(prompt: string): string[] {
  const input = String(prompt ?? "");
  if (!input.includes("/")) {
    return [];
  }

  const found: string[] = [];
  const seen = new Set<string>();
  SLASH_SKILL_TRIGGER_REGEX.lastIndex = 0;

  let match: RegExpExecArray | null;
  while ((match = SLASH_SKILL_TRIGGER_REGEX.exec(input)) !== null) {
    const slug = match[1].toLowerCase();
    if (!seen.has(slug)) {
      seen.add(slug);
      found.push(slug);
    }
  }

  return found;
}

/**
 * Parses a SKILL.md document with optional YAML frontmatter delimited by `---`.
 * Always returns `{ name?, slug?, description?, body }` without throwing on
 * partial or missing frontmatter.
 */
export function parseSkillMarkdown(markdown: string): ParsedSkillFrontmatter {
  const normalized = String(markdown ?? "").replace(/^\uFEFF/, "").replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");

  if (lines.length === 0 || lines[0].trim() !== "---") {
    return { body: normalized.trim() };
  }

  let closingIdx = -1;
  for (let i = 1; i < lines.length; i++) {
    if (lines[i].trim() === "---") {
      closingIdx = i;
      break;
    }
  }

  if (closingIdx === -1) {
    return { body: normalized.trim() };
  }

  const scalars: Record<string, string> = {};
  for (let i = 1; i < closingIdx; i++) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#") || /^\s*-\s+/.test(line)) {
      continue;
    }
    const match = /^([a-zA-Z_][a-zA-Z0-9_-]*)\s*:\s*(.*)$/.exec(line);
    if (!match) {
      continue;
    }
    const key = match[1].toLowerCase();
    const rawValue = match[2].trim();
    if (rawValue === "|" || rawValue === ">") {
      continue;
    }
    scalars[key] = unquoteYamlScalar(rawValue);
  }

  const body = lines.slice(closingIdx + 1).join("\n").trim();

  const result: ParsedSkillFrontmatter = { body };
  if (scalars.name) result.name = scalars.name;
  if (scalars.slug) result.slug = scalars.slug;
  if (scalars.description) result.description = scalars.description;
  return result;
}

function isSkillEnabled(
  enabledSet: Set<string>,
  identifiers: string[]
): boolean {
  for (const id of identifiers) {
    if (id && enabledSet.has(id.toLowerCase())) {
      return true;
    }
  }
  return false;
}

/**
 * Builds the compact progressive-disclosure skill index injected into the
 * agent system prompt. Includes ONLY `name`, `slug`, and `description` — NEVER
 * full skill markdown bodies.
 */
export function buildSkillIndexPrompt(
  orgSkills: OrgSkill[],
  personalSkills: PersonalSkill[],
  enabledIds: string[]
): string {
  if (!enabledIds || enabledIds.length === 0) {
    return "";
  }

  const enabledSet = new Set(
    enabledIds
      .map((id) => String(id ?? "").trim().toLowerCase())
      .filter(Boolean)
  );
  if (enabledSet.size === 0) {
    return "";
  }

  const entries: Array<{ slug: string; name: string; description: string; scope: "org" | "personal" }> = [];
  const seenSlugs = new Set<string>();

  // Personal skills take precedence if a personal skill shares a slug with an org skill
  for (const skill of personalSkills) {
    const slugKey = skill.slug.trim().toLowerCase();
    const matched = isSkillEnabled(enabledSet, [
      skill.id,
      skill.slug,
      `personal:${skill.slug}`,
      `personal:${skill.id}`,
    ]);
    if (!matched || !slugKey || seenSlugs.has(slugKey)) {
      continue;
    }
    seenSlugs.add(slugKey);
    entries.push({
      slug: skill.slug.trim(),
      name: sanitizeSingleLine(skill.name || skill.slug),
      description: sanitizeSingleLine(skill.description),
      scope: "personal",
    });
  }

  for (const skill of orgSkills) {
    const slugKey = skill.slug.trim().toLowerCase();
    const matched = isSkillEnabled(enabledSet, [skill.slug, `org:${skill.slug}`]);
    if (!matched || !slugKey || seenSlugs.has(slugKey)) {
      continue;
    }
    seenSlugs.add(slugKey);
    entries.push({
      slug: skill.slug.trim(),
      name: sanitizeSingleLine(skill.name || skill.slug),
      description: sanitizeSingleLine(skill.description),
      scope: "org",
    });
  }

  if (entries.length === 0) {
    return "";
  }

  const lines = [
    "## Available Room Skills (Progressive Disclosure)",
    "Call `load_skill` with the skill's `slug` to load its full step-by-step instructions and bundled file manifest (then `read_skill_file` for any needed references/templates):",
    ...entries.map(
      (entry) =>
        `- **${entry.name}** (\`slug: ${entry.slug}\`, ${entry.scope}): ${entry.description || "No description provided."}`
    ),
  ];

  return lines.join("\n");
}

function findPersonalSkillMatch(
  normalizedSlug: string,
  personalSkills: PersonalSkill[]
): PersonalSkill | null {
  for (const personal of personalSkills) {
    const pSlug = personal.slug.trim().toLowerCase();
    const pId = personal.id.trim().toLowerCase();
    if (pSlug === normalizedSlug || pId === normalizedSlug || `personal:${pSlug}` === normalizedSlug) {
      return personal;
    }
  }
  return null;
}

function findOrgSkillMatch(
  normalizedSlug: string,
  orgSkills: OrgSkill[]
): OrgSkill | null {
  for (const org of orgSkills) {
    const oSlug = org.slug.trim().toLowerCase();
    if (oSlug === normalizedSlug || `org:${oSlug}` === normalizedSlug) {
      return org;
    }
  }
  return null;
}

/**
 * Synchronously resolves a skill by slug (or personal skill id) across personal
 * and org skills. Returns normalized body markdown (stripping redundant YAML
 * frontmatter if present).
 */
export function resolveSkillBySlug(
  slug: string,
  orgSkills: OrgSkill[],
  personalSkills: PersonalSkill[]
): ResolvedSkill | null {
  const trimmed = String(slug ?? "").trim();
  if (!trimmed) {
    return null;
  }
  const normalized = trimmed.toLowerCase();

  const personal = findPersonalSkillMatch(normalized, personalSkills);
  if (personal) {
    const parsed = parseSkillMarkdown(personal.bodyMarkdown);
    return {
      slug: personal.slug.trim(),
      name: personal.name || parsed.name || personal.slug,
      description: personal.description || parsed.description || "",
      bodyMarkdown: parsed.body || personal.bodyMarkdown.trim(),
      scope: "personal",
    };
  }

  const org = findOrgSkillMatch(normalized, orgSkills);
  if (org) {
    const parsed = parseSkillMarkdown(org.body_markdown);
    return {
      slug: org.slug.trim(),
      name: org.name || parsed.name || org.slug,
      description: org.description || parsed.description || "",
      bodyMarkdown: parsed.body || org.body_markdown.trim(),
      scope: "org",
    };
  }

  return null;
}

/**
 * Lazily loads a complete skill bundle (full `SKILL.md` instructions + bundled
 * file manifest for `references/`, `templates/`, `scripts/`).
 *
 * - Personal skills take precedence over Org skills with the same slug and fetch
 *   bundled file entries via `repo.listPersonalSkillFiles?.(id)`.
 * - Org skills lazily fetch `SKILL.md` via `gateway.getCatalogSkillFile?.(slug, "SKILL.md")`
 *   when `body_markdown` is empty, and normalize bundled files from `org.files`.
 */
export async function loadFullSkillBundle(
  slug: string,
  deps: SkillBundleLoadDeps
): Promise<LoadedSkillBundle | null> {
  const trimmed = String(slug ?? "").trim();
  if (!trimmed) {
    return null;
  }
  const normalized = trimmed.toLowerCase();

  // Personal skill takes precedence
  const personal = findPersonalSkillMatch(normalized, deps.personalSkills ?? []);
  if (personal) {
    const parsed = parseSkillMarkdown(personal.bodyMarkdown);
    const rawFiles = (await deps.repo?.listPersonalSkillFiles?.(personal.id)) ?? [];
    const files: SkillBundleFileEntry[] = [];

    for (const file of rawFiles) {
      let canonicalPath: string;
      try {
        canonicalPath = validateSkillRelativePath(file.relativePath);
      } catch {
        continue;
      }
      if (canonicalPath === "SKILL.md") {
        continue;
      }
      files.push({
        relativePath: canonicalPath,
        mimeType: file.mimeType || inferSkillFileMime(canonicalPath),
        sizeBytes: file.sizeBytes,
        executableInPyodide: isPyodideExecutableScript(canonicalPath),
        unsupportedScript: isUnsupportedShellOrBinaryScript(canonicalPath),
      });
    }

    return {
      slug: personal.slug.trim(),
      name: personal.name || parsed.name || personal.slug,
      description: personal.description || parsed.description || "",
      bodyMarkdown: parsed.body || personal.bodyMarkdown.trim(),
      scope: "personal",
      skillId: personal.id,
      files,
    };
  }

  // Org skill fallback
  const org = findOrgSkillMatch(normalized, deps.orgSkills ?? []);
  if (org) {
    const canonicalSlug = org.slug.trim();
    let rawMarkdown = org.body_markdown ?? "";
    if (!rawMarkdown.trim() && deps.gateway?.getCatalogSkillFile) {
      const fetched = await deps.gateway.getCatalogSkillFile(canonicalSlug, "SKILL.md", deps.signal);
      rawMarkdown = fetched.text;
    }

    const parsed = parseSkillMarkdown(rawMarkdown);
    const files: SkillBundleFileEntry[] = [];
    for (const entry of org.files ?? []) {
      let canonicalPath: string;
      try {
        canonicalPath = validateSkillRelativePath(entry.relative_path);
      } catch {
        continue;
      }
      if (canonicalPath === "SKILL.md") {
        continue;
      }
      files.push({
        relativePath: canonicalPath,
        mimeType: entry.mime_type || inferSkillFileMime(canonicalPath),
        sizeBytes: entry.size_bytes,
        executableInPyodide: isPyodideExecutableScript(canonicalPath),
        unsupportedScript: isUnsupportedShellOrBinaryScript(canonicalPath),
      });
    }

    return {
      slug: canonicalSlug,
      name: org.name || parsed.name || canonicalSlug,
      description: org.description || parsed.description || "",
      bodyMarkdown: parsed.body || rawMarkdown.trim(),
      scope: "org",
      files,
    };
  }

  return null;
}

/**
 * Reads a bundled skill file (`SKILL.md`, `references/...`, `templates/...`,
 * or `scripts/...`) lazily from either Personal storage (`WorkspaceRepository`)
 * or Org catalog (`GatewayClientInterface.getCatalogSkillFile`), enforcing
 * strict canonical relative-path validation before any I/O.
 */
export async function readSkillBundledFile(
  slug: string,
  relativePath: string,
  deps: SkillBundleLoadDeps
): Promise<ReadSkillFileResult> {
  const canonicalPath = validateSkillRelativePath(relativePath);
  const trimmedSlug = String(slug ?? "").trim();
  if (!trimmedSlug) {
    throw new Error("Skill slug must not be empty.");
  }
  const normalized = trimmedSlug.toLowerCase();

  // Personal skill takes precedence
  const personal = findPersonalSkillMatch(normalized, deps.personalSkills ?? []);
  if (personal) {
    const canonicalSlug = personal.slug.trim();
    if (canonicalPath === "SKILL.md") {
      return {
        slug: canonicalSlug,
        relativePath: "SKILL.md",
        scope: "personal",
        text: personal.bodyMarkdown,
        contentType: "text/markdown",
        sizeBytes: utf8Encoder.encode(personal.bodyMarkdown).byteLength,
      };
    }

    if (!deps.repo?.readPersonalSkillFileText) {
      throw new Error(
        `Personal skill file storage is unavailable for reading "${canonicalSlug}/${canonicalPath}".`
      );
    }

    const text = await deps.repo.readPersonalSkillFileText(personal.id, canonicalPath);
    if (text === null || text === undefined) {
      throw new Error(`Bundled file "${canonicalPath}" not found in personal skill "${canonicalSlug}".`);
    }

    const fileEntries = (await deps.repo.listPersonalSkillFiles?.(personal.id)) ?? [];
    const meta = fileEntries.find((f) => f.relativePath === canonicalPath);
    return {
      slug: canonicalSlug,
      relativePath: canonicalPath,
      scope: "personal",
      text,
      contentType: meta?.mimeType || inferSkillFileMime(canonicalPath),
      sizeBytes: meta?.sizeBytes ?? utf8Encoder.encode(text).byteLength,
    };
  }

  // Org skill
  const org = findOrgSkillMatch(normalized, deps.orgSkills ?? []);
  if (org) {
    const canonicalSlug = org.slug.trim();
    if (canonicalPath === "SKILL.md" && !deps.gateway?.getCatalogSkillFile && org.body_markdown?.trim()) {
      return {
        slug: canonicalSlug,
        relativePath: "SKILL.md",
        scope: "org",
        text: org.body_markdown,
        contentType: "text/markdown",
        sizeBytes: utf8Encoder.encode(org.body_markdown).byteLength,
      };
    }

    if (!deps.gateway?.getCatalogSkillFile) {
      throw new Error(
        `Gateway client does not support lazy skill file fetching for "${canonicalSlug}/${canonicalPath}".`
      );
    }

    const fetched = await deps.gateway.getCatalogSkillFile(canonicalSlug, canonicalPath, deps.signal);
    return {
      slug: canonicalSlug,
      relativePath: canonicalPath,
      scope: "org",
      text: fetched.text,
      contentType: fetched.contentType || inferSkillFileMime(canonicalPath),
      sizeBytes: fetched.bytes?.byteLength ?? utf8Encoder.encode(fetched.text).byteLength,
    };
  }

  throw new Error(`Skill "${trimmedSlug}" was not found.`);
}

/**
 * Formats a loaded skill bundle (instructions + bundled file manifest) for
 * injection into a `load_skill` tool output or `/skill-name` prompt block.
 */
export function formatLoadedSkillBundle(bundle: LoadedSkillBundle): string {
  const sections: string[] = [
    `# Skill: ${bundle.name} (${bundle.slug}, ${bundle.scope})`,
    bundle.bodyMarkdown,
  ];

  if (bundle.files.length > 0) {
    const manifestLines = bundle.files.map((file) => {
      if (file.executableInPyodide) {
        return `- \`${file.relativePath}\` (pure-Python script, ${file.sizeBytes} bytes) — mounted read-only in Pyodide at \`/workspace/skills/${bundle.slug}/${file.relativePath}\` during \`run_python\`; inspect via \`read_skill_file("${bundle.slug}", "${file.relativePath}")\``;
      }
      if (file.unsupportedScript) {
        return `- \`${file.relativePath}\` (${file.mimeType}, ${file.sizeBytes} bytes) — [UNSUPPORTED in v1 Pyodide: shell/native-CLI script cannot execute in browser WASM; wrap behind an approved MCP server or use K8sSandboxExecutor]`;
      }
      return `- \`${file.relativePath}\` (${file.mimeType}, ${file.sizeBytes} bytes) — read via \`read_skill_file("${bundle.slug}", "${file.relativePath}")\``;
    });
    sections.push(`## Bundled Skill Files\n${manifestLines.join("\n")}`);
  }

  return sections.join("\n\n");
}
