import type { ArtifactKind } from "../types/contracts";

export type RecencyOption = "any" | "24h" | "7d" | "30d" | "90d";

export interface MetadataFilters {
  component: string;
  status: string;
  author: string;
}

const RECENCY_MS: Record<Exclude<RecencyOption, "any">, number> = {
  "24h": 24 * 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
  "30d": 30 * 24 * 60 * 60 * 1000,
  "90d": 90 * 24 * 60 * 60 * 1000,
};

export const RECENCY_OPTIONS: { value: RecencyOption; label: string }[] = [
  { value: "any", label: "Any time" },
  { value: "24h", label: "24h" },
  { value: "7d", label: "7d" },
  { value: "30d", label: "30d" },
  { value: "90d", label: "90d" },
];

export function computeDateFrom(recency: RecencyOption): string | null {
  if (recency === "any") return null;
  return new Date(Date.now() - RECENCY_MS[recency]).toISOString();
}

export function buildFilterRecord(filters: MetadataFilters): Record<string, string> {
  const out: Record<string, string> = {};
  const component = filters.component.trim();
  const status = filters.status.trim();
  const author = filters.author.trim();
  if (component) out.component = component;
  if (status) out.status = status;
  if (author) out.author = author;
  return out;
}

export function hasActiveMetadataFilters(filters: MetadataFilters): boolean {
  return Boolean(filters.component.trim() || filters.status.trim() || filters.author.trim());
}

export function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

const STOP_WORDS = new Set([
  "the",
  "and",
  "for",
  "with",
  "from",
  "that",
  "this",
  "are",
  "was",
  "were",
  "have",
  "has",
  "not",
  "but",
  "can",
  "how",
  "why",
  "what",
  "when",
  "where",
]);

export function tokenizeQuery(query: string): string[] {
  const rawTokens = query
    .trim()
    .split(/[\s,;"'()[\]{}]+/)
    .map((t) => t.trim())
    .filter((t) => t.length >= 2);

  const unique = new Map<string, string>();
  for (const token of rawTokens) {
    const lower = token.toLowerCase();
    if (STOP_WORDS.has(lower) && rawTokens.length > 1) continue;
    if (!unique.has(lower)) {
      unique.set(lower, token);
    }
  }

  return Array.from(unique.values())
    .sort((a, b) => b.length - a.length)
    .slice(0, 12);
}

export function isSafeHttpUrl(url: string | null | undefined): boolean {
  if (!url) return false;
  try {
    const parsed = new URL(url.trim());
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function formatBytes(bytes: number | null | undefined): string {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = bytes;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val >= 10 || idx === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
}

export function formatTokenCount(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return "0";
  if (tokens >= 1000) {
    const k = tokens / 1000;
    return `${k >= 10 ? Math.round(k) : k.toFixed(1)}k`;
  }
  return String(Math.round(tokens));
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatShortDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

export function formatRelativeTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const diffSec = Math.floor((Date.now() - date.getTime()) / 1000);
  if (diffSec < 0) return formatDateTime(iso);
  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDay = Math.floor(diffHr / 24);
  if (diffDay < 30) return `${diffDay}d ago`;
  return formatShortDate(iso);
}

export function formatSourceLabel(source: string): string {
  if (source === "all") return "All Sources";
  if (source === "kb_postgres") return "Knowledge Base";
  if (source === "jira") return "Jira";
  if (source === "slack") return "Slack";
  if (source === "confluence") return "Confluence";
  if (source === "github") return "GitHub";
  return source
    .split(/[_-]+/)
    .map((part) => (part ? part[0].toUpperCase() + part.slice(1) : ""))
    .join(" ");
}

export function getSourceBadgeClass(source: string): string {
  switch (source.toLowerCase()) {
    case "kb_postgres":
    case "confluence":
      return "bg-indigo-50 text-indigo-700 ring-1 ring-inset ring-indigo-200";
    case "jira":
      return "bg-sky-50 text-sky-700 ring-1 ring-inset ring-sky-200";
    case "slack":
      return "bg-fuchsia-50 text-fuchsia-700 ring-1 ring-inset ring-fuchsia-200";
    case "github":
      return "bg-slate-800 text-slate-100 ring-1 ring-inset ring-slate-700";
    default:
      return "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-200";
  }
}

export function isTextEditableKind(kind: ArtifactKind): boolean {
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

export function defaultMimeForKind(kind: ArtifactKind): string {
  switch (kind) {
    case "markdown":
      return "text/markdown";
    case "html":
      return "text/html";
    case "svg":
      return "image/svg+xml";
    case "json":
      return "application/json";
    case "csv":
      return "text/csv";
    case "pdf":
      return "application/pdf";
    case "image":
      return "image/png";
    default:
      return "text/plain";
  }
}

export function slugifyName(name: string): string {
  return (
    name
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 64) || "workspace"
  );
}
