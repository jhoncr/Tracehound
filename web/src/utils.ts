import type { ActiveTab, MetadataFilters, RecencyOption } from "./types";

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

export function isValidRecency(value: string | null): value is RecencyOption {
  return value === "any" || value === "24h" || value === "7d" || value === "30d" || value === "90d";
}

export function computeDateFrom(recency: RecencyOption): string | null {
  if (recency === "any") return null;
  const ms = RECENCY_MS[recency];
  return new Date(Date.now() - ms).toISOString();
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

  // Sort longest first so compound error codes highlight completely before substrings
  return Array.from(unique.values())
    .sort((a, b) => b.length - a.length)
    .slice(0, 12);
}

export function isSafeHttpUrl(url: string | null | undefined): boolean {
  if (!url) return false;
  try {
    const parsed = new URL(url, window.location.origin);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "Never";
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
  if (!iso) return "Never";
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

export interface UrlState {
  q: string;
  source: string;
  recency: RecencyOption;
  tab: ActiveTab;
}

export function readUrlState(): UrlState {
  const params = new URLSearchParams(window.location.search);
  const q = params.get("q") ?? "";
  const source = params.get("source") || "all";
  const rawRecency = params.get("recency");
  const recency: RecencyOption = isValidRecency(rawRecency) ? rawRecency : "any";
  const tab: ActiveTab = params.get("tab") === "admin" ? "admin" : "search";
  return { q, source, recency, tab };
}

export function syncUrlState(state: UrlState): void {
  const params = new URLSearchParams();
  const trimmedQ = state.q.trim();
  if (trimmedQ) params.set("q", trimmedQ);
  if (state.source && state.source !== "all") params.set("source", state.source);
  if (state.recency && state.recency !== "any") params.set("recency", state.recency);
  if (state.tab === "admin") params.set("tab", "admin");

  const qs = params.toString();
  const nextUrl = qs ? `${window.location.pathname}?${qs}` : window.location.pathname;
  if (`${window.location.pathname}${window.location.search}` !== nextUrl) {
    window.history.replaceState(null, "", nextUrl);
  }
}
