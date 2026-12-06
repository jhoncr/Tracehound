/**
 * Artifact kind detection, media size/page limits, and HTML/SVG tag stripping
 * shared across repository, BM25 indexing, and media ingestion pipeline.
 */

import type { ArtifactKind } from "../types/contracts";

export const MEDIA_LIMITS = {
  TEXT_MAX_BYTES: 10 * 1024 * 1024,
  HTML_MAX_BYTES: 10 * 1024 * 1024,
  PDF_MAX_BYTES: 50 * 1024 * 1024,
  PDF_MAX_PAGES: 500,
  IMAGE_MAX_BYTES: 15 * 1024 * 1024,
  SCANNED_PDF_AVG_CHARS: 20,
} as const;

const CODE_EXTENSIONS = new Set([
  "ts",
  "tsx",
  "js",
  "jsx",
  "mjs",
  "cjs",
  "py",
  "pyw",
  "go",
  "rs",
  "java",
  "kt",
  "kts",
  "scala",
  "c",
  "h",
  "cpp",
  "cc",
  "cxx",
  "hpp",
  "cs",
  "rb",
  "php",
  "swift",
  "sh",
  "bash",
  "zsh",
  "fish",
  "ps1",
  "sql",
  "yaml",
  "yml",
  "toml",
  "ini",
  "conf",
  "cfg",
  "env",
  "xml",
  "css",
  "scss",
  "sass",
  "less",
  "tf",
  "hcl",
  "dockerfile",
  "makefile",
  "graphql",
  "gql",
  "proto",
  "r",
  "lua",
  "pl",
]);

const IMAGE_EXTENSIONS = new Set(["png", "jpg", "jpeg", "webp", "gif"]);

function extractExtension(filename: string): string {
  const base = filename.split(/[\\/]/).pop() ?? filename;
  const lower = base.toLowerCase();
  if (lower === "dockerfile" || lower === "makefile") {
    return lower;
  }
  const dot = lower.lastIndexOf(".");
  if (dot <= 0 || dot === lower.length - 1) {
    return "";
  }
  return lower.slice(dot + 1);
}

export function detectArtifactKind(name: string, mimeType: string): ArtifactKind {
  const ext = extractExtension(name);
  const mime = (mimeType || "").toLowerCase().split(";")[0].trim();

  if (ext === "pdf" || mime === "application/pdf") {
    return "pdf";
  }
  if (ext === "svg" || mime === "image/svg+xml") {
    return "svg";
  }
  if (
    IMAGE_EXTENSIONS.has(ext) ||
    mime === "image/png" ||
    mime === "image/jpeg" ||
    mime === "image/jpg" ||
    mime === "image/webp" ||
    mime === "image/gif"
  ) {
    return "image";
  }
  if (ext === "html" || ext === "htm" || mime === "text/html") {
    return "html";
  }
  if (ext === "md" || ext === "markdown" || ext === "mdx" || mime === "text/markdown") {
    return "markdown";
  }
  if (
    ext === "json" ||
    ext === "jsonl" ||
    ext === "ndjson" ||
    mime === "application/json" ||
    mime.endsWith("+json")
  ) {
    return "json";
  }
  if (ext === "csv" || ext === "tsv" || mime === "text/csv" || mime === "text/tab-separated-values") {
    return "csv";
  }
  if (ext === "log" || mime === "text/x-log") {
    return "log";
  }
  if (
    CODE_EXTENSIONS.has(ext) ||
    mime === "application/javascript" ||
    mime === "text/javascript" ||
    mime === "application/typescript" ||
    mime === "text/x-python" ||
    mime === "application/x-yaml" ||
    mime === "text/yaml" ||
    mime === "application/xml" ||
    mime === "text/xml" ||
    mime === "text/css"
  ) {
    return "code";
  }

  return "text";
}

/**
 * Strips HTML/SVG markup tags, script/style blocks, and comments to produce
 * clean searchable text for local BM25 indexing while preserving line breaks.
 */
export function stripHtmlTags(markup: string): string {
  if (!markup) {
    return "";
  }
  return markup
    .replace(/<!--[\s\S]*?-->/g, " ")
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, "\n")
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, "\n")
    .replace(/<\/?(?:p|div|section|article|header|footer|h[1-6]|li|tr|br|hr|pre|blockquote)\b[^>]*>/gi, "\n")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;/gi, " ")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&amp;/gi, "&")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/gi, "'")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}
