/**
 * Progressive-disclosure SKILL.md parser, prompt indexer, and slug resolver.
 *
 * Security & token-budget contract (TRD §6.2):
 * - `buildSkillIndexPrompt` ONLY exposes `name`, `slug`, and single-line `description`
 *   in the system prompt — NEVER full skill bodies!
 * - Full skill instructions are loaded lazily on demand via the `load_skill(slug)` tool.
 */

import type { OrgSkill, PersonalSkill } from "../types/contracts";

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
    "Call `load_skill` with the skill's `slug` to load its full step-by-step instructions before following it:",
    ...entries.map(
      (entry) =>
        `- **${entry.name}** (\`slug: ${entry.slug}\`, ${entry.scope}): ${entry.description || "No description provided."}`
    ),
  ];

  return lines.join("\n");
}

/**
 * Resolves a skill by slug (or personal skill id) across personal and org skills.
 * Returns normalized body markdown (stripping redundant YAML frontmatter if present).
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

  for (const personal of personalSkills) {
    if (
      personal.slug.trim().toLowerCase() === normalized ||
      personal.id.trim().toLowerCase() === normalized ||
      `personal:${personal.slug.trim().toLowerCase()}` === normalized
    ) {
      const parsed = parseSkillMarkdown(personal.bodyMarkdown);
      return {
        slug: personal.slug.trim(),
        name: personal.name || parsed.name || personal.slug,
        description: personal.description || parsed.description || "",
        bodyMarkdown: parsed.body || personal.bodyMarkdown.trim(),
        scope: "personal",
      };
    }
  }

  for (const org of orgSkills) {
    if (
      org.slug.trim().toLowerCase() === normalized ||
      `org:${org.slug.trim().toLowerCase()}` === normalized
    ) {
      const parsed = parseSkillMarkdown(org.body_markdown);
      return {
        slug: org.slug.trim(),
        name: org.name || parsed.name || org.slug,
        description: org.description || parsed.description || "",
        bodyMarkdown: parsed.body || org.body_markdown.trim(),
        scope: "org",
      };
    }
  }

  return null;
}
