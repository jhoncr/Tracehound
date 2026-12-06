import type { ArtifactKind, MetadataFilters, RecencyOption } from "../api/types";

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
    const base = typeof window !== "undefined" ? window.location.origin : "http://localhost";
    const parsed = new URL(url, base);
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
  return source
    .split(/[_-]+/)
    .map((part) => (part ? part[0].toUpperCase() + part.slice(1) : ""))
    .join(" ");
}

export function getSourceBadgeClass(source: string): string {
  switch (source) {
    case "kb_postgres":
      return "bg-indigo-50 text-indigo-700 ring-1 ring-inset ring-indigo-200";
    case "jira":
      return "bg-sky-50 text-sky-700 ring-1 ring-inset ring-sky-200";
    case "slack":
      return "bg-fuchsia-50 text-fuchsia-700 ring-1 ring-inset ring-fuchsia-200";
    default:
      return "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-200";
  }
}

export function getRoleBadgeClass(role: string): string {
  switch (role) {
    case "owner":
      return "bg-indigo-50 text-indigo-700 ring-1 ring-inset ring-indigo-200";
    case "editor":
      return "bg-emerald-50 text-emerald-700 ring-1 ring-inset ring-emerald-200";
    case "viewer":
      return "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-200";
    default:
      return "bg-slate-100 text-slate-600 ring-1 ring-inset ring-slate-200";
  }
}

export function getProcessingStatusBadge(status: string): { label: string; className: string } {
  switch (status) {
    case "ready":
      return { label: "Ready", className: "bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200" };
    case "processing":
      return { label: "Processing", className: "bg-indigo-50 text-indigo-700 ring-1 ring-indigo-200" };
    case "queued":
      return { label: "Queued", className: "bg-amber-50 text-amber-700 ring-1 ring-amber-200" };
    case "failed":
      return { label: "Failed", className: "bg-rose-50 text-rose-700 ring-1 ring-rose-200" };
    case "skipped":
      return { label: "Ready", className: "bg-slate-100 text-slate-600 ring-1 ring-slate-200" };
    default:
      return { label: status, className: "bg-slate-100 text-slate-600 ring-1 ring-slate-200" };
  }
}

/**
 * Infers Workbench ArtifactKind + MIME type from a browser File object.
 * Strictly classifies SVG as "svg" (never raster "image") per TRD §5.3.
 */
export function classifyFileForUpload(file: File): { kind: ArtifactKind; mimeType: string } {
  const nameLower = file.name.toLowerCase();
  const ext = nameLower.includes(".") ? nameLower.slice(nameLower.lastIndexOf(".") + 1) : "";
  const rawType = (file.type || "").toLowerCase();

  if (ext === "svg" || rawType === "image/svg+xml") {
    return { kind: "svg", mimeType: "image/svg+xml" };
  }
  if (ext === "html" || ext === "htm" || rawType === "text/html") {
    return { kind: "html", mimeType: "text/html" };
  }
  if (ext === "pdf" || rawType === "application/pdf") {
    return { kind: "pdf", mimeType: "application/pdf" };
  }
  if (
    ext === "png" ||
    ext === "jpg" ||
    ext === "jpeg" ||
    ext === "webp" ||
    ext === "gif" ||
    rawType === "image/png" ||
    rawType === "image/jpeg" ||
    rawType === "image/webp" ||
    rawType === "image/gif"
  ) {
    const mime =
      rawType && rawType.startsWith("image/") && rawType !== "image/svg+xml"
        ? rawType
        : ext === "jpg" || ext === "jpeg"
        ? "image/jpeg"
        : ext === "webp"
        ? "image/webp"
        : ext === "gif"
        ? "image/gif"
        : "image/png";
    return { kind: "image", mimeType: mime };
  }
  if (ext === "md" || ext === "markdown" || rawType === "text/markdown") {
    return { kind: "markdown", mimeType: "text/markdown" };
  }
  if (ext === "json" || rawType === "application/json") {
    return { kind: "json", mimeType: "application/json" };
  }
  if (ext === "csv" || rawType === "text/csv") {
    return { kind: "csv", mimeType: "text/csv" };
  }
  if (ext === "log") {
    return { kind: "log", mimeType: "text/plain" };
  }
  if (
    [
      "py",
      "ts",
      "tsx",
      "js",
      "jsx",
      "go",
      "rs",
      "java",
      "c",
      "cpp",
      "h",
      "sh",
      "bash",
      "sql",
      "yaml",
      "yml",
      "toml",
      "xml",
      "css",
      "dockerfile",
    ].includes(ext)
  ) {
    return { kind: "code", mimeType: rawType || "text/plain" };
  }
  return { kind: "text", mimeType: rawType || "text/plain" };
}
