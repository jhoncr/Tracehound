export interface ParsedSkillFrontmatter {
  name: string;
  slug: string;
  description: string;
  tags: string[];
  allowed_tools: string[];
  bodyMarkdown: string;
}

export interface SkillValidationResult {
  valid: boolean;
  errors: string[];
  warnings: string[];
  parsed: ParsedSkillFrontmatter | null;
}

const SLUG_RE = /^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$/;
const MAX_DESCRIPTION_LEN = 300;
const MAX_TAGS = 10;
const MAX_TAG_LEN = 32;
const MAX_BODY_BYTES = 64 * 1024;

function parseInlineYamlList(raw: string): string[] {
  const trimmed = raw.trim();
  if (!trimmed.startsWith("[") || !trimmed.endsWith("]")) {
    return [];
  }
  const inner = trimmed.slice(1, -1).trim();
  if (!inner) return [];
  return inner
    .split(",")
    .map((item) => item.trim().replace(/^['"]|['"]$/g, ""))
    .filter(Boolean);
}

function unquoteYamlValue(raw: string): string {
  const trimmed = raw.trim();
  if (
    (trimmed.startsWith('"') && trimmed.endsWith('"')) ||
    (trimmed.startsWith("'") && trimmed.endsWith("'"))
  ) {
    return trimmed.slice(1, -1);
  }
  return trimmed;
}

/**
 * Live client-side validator for SKILL.md frontmatter and body matching TRD §6.4.
 */
export function validateSkillMarkdown(rawMarkdown: string): SkillValidationResult {
  const errors: string[] = [];
  const warnings: string[] = [];

  const normalized = rawMarkdown.replace(/\r\n/g, "\n");
  if (!normalized.startsWith("---\n")) {
    return {
      valid: false,
      errors: ["SKILL.md must begin with YAML frontmatter delimited by '---'."],
      warnings,
      parsed: null,
    };
  }

  const endIdx = normalized.indexOf("\n---", 4);
  if (endIdx === -1) {
    return {
      valid: false,
      errors: ["Unclosed YAML frontmatter: missing closing '---' delimiter."],
      warnings,
      parsed: null,
    };
  }

  const frontmatterBlock = normalized.slice(4, endIdx);
  const bodyStart = normalized.indexOf("\n", endIdx + 1);
  const bodyMarkdown = bodyStart === -1 ? "" : normalized.slice(bodyStart + 1).trim();

  const scalars: Record<string, string> = {};
  const lists: Record<string, string[]> = {};
  let currentListKey: string | null = null;

  for (const rawLine of frontmatterBlock.split("\n")) {
    const trimmed = rawLine.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;

    if (currentListKey && /^\s*-\s+/.test(rawLine)) {
      const val = unquoteYamlValue(rawLine.replace(/^\s*-\s+/, ""));
      if (val) lists[currentListKey].push(val);
      continue;
    }

    const kvMatch = /^([a-zA-Z_][a-zA-Z0-9_-]*)\s*:\s*(.*)$/.exec(rawLine);
    if (!kvMatch) {
      errors.push(`Invalid frontmatter line: "${trimmed}"`);
      currentListKey = null;
      continue;
    }

    const key = kvMatch[1];
    const value = kvMatch[2].trim();

    if (key === "tags" || key === "allowed_tools") {
      if (value.startsWith("[")) {
        lists[key] = parseInlineYamlList(value);
        currentListKey = null;
      } else if (!value) {
        lists[key] = [];
        currentListKey = key;
      } else {
        lists[key] = [unquoteYamlValue(value)];
        currentListKey = null;
      }
    } else {
      currentListKey = null;
      if (value === "|" || value === ">") {
        errors.push(`Field "${key}" must be a single-line value.`);
      } else {
        scalars[key] = unquoteYamlValue(value);
      }
    }
  }

  const name = (scalars.name ?? "").trim();
  const slug = (scalars.slug ?? scalars.name ?? "").trim();
  const description = (scalars.description ?? "").trim();
  const tags = lists.tags ?? [];
  const allowedTools = lists.allowed_tools ?? [];

  if (!name) {
    errors.push('Frontmatter requires "name".');
  }

  if (!slug) {
    errors.push('Frontmatter requires "slug" (or a valid slug-formatted "name").');
  } else if (!SLUG_RE.test(slug)) {
    errors.push(
      `Invalid slug "${slug}": must be 3–64 chars of lowercase letters, digits, and hyphens (e.g. "k8s-pod-triage").`
    );
  }

  if (!description) {
    errors.push('Frontmatter requires "description".');
  } else {
    if (description.length > MAX_DESCRIPTION_LEN) {
      errors.push(
        `Description is ${description.length} characters (maximum ${MAX_DESCRIPTION_LEN}).`
      );
    }
    if (/[\r\n\x00-\x1f]/.test(description)) {
      errors.push("Description must be single-line plain text without control characters.");
    }
    if (/^#+\s/.test(description)) {
      warnings.push("Markdown headings in description will be stripped by the server.");
    }
  }

  if (tags.length > MAX_TAGS) {
    errors.push(`Too many tags (${tags.length}); maximum is ${MAX_TAGS}.`);
  }
  for (const tag of tags) {
    if (tag.length > MAX_TAG_LEN) {
      errors.push(`Tag "${tag}" exceeds ${MAX_TAG_LEN} characters.`);
    }
  }

  if (!bodyMarkdown) {
    warnings.push("Skill body markdown is empty.");
  }
  const bodyBytes = new TextEncoder().encode(bodyMarkdown).length;
  if (bodyBytes > MAX_BODY_BYTES) {
    errors.push(`Skill body is ${(bodyBytes / 1024).toFixed(1)} KB (maximum 64 KB).`);
  }

  return {
    valid: errors.length === 0,
    errors,
    warnings,
    parsed: {
      name,
      slug,
      description,
      tags,
      allowed_tools: allowedTools,
      bodyMarkdown,
    },
  };
}

export const SAMPLE_SKILL_TEMPLATE = `---
name: incident-root-cause-triage
slug: incident-root-cause-triage
description: Correlates Tracehound logs, Jira tickets, and room artifacts to produce a structured incident root-cause summary.
tags: [incident, sre, triage]
allowed_tools: [search_knowledge, get_document_context, search_room_artifacts, save_artifact]
---

# Incident Root-Cause Triage

## Workflow
1. Search Tracehound for the primary error code and service name.
2. Cross-reference uploaded room logs or PDF runbooks via \`search_room_artifacts\`.
3. Produce a concise timeline, blast radius, mitigation steps, and cited root cause.
4. Save the final report as a Markdown artifact using \`save_artifact\`.
`;
