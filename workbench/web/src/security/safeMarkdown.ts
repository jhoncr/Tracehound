/**
 * Safe link validation and sanitization for Markdown and citation surfaces.
 *
 * Security invariants (TRD §4.3):
 * - Allowlist ONLY `https:`, `http:`, and `mailto:` schemes.
 * - Reject `javascript:`, `data:`, `vbscript:`, `blob:`, `file:`, etc.
 * - Reject ASCII control characters (`\x00-\x1f`, `\x7f`), including embedded
 *   tabs/newlines used to bypass naive scheme regexes (`java\tscript:`).
 * - Reject protocol-relative (`//evil.com`), backslash (`\\evil.com`), and
 *   malformed scheme-relative (`https:evil.com`) bypasses.
 */

const ALLOWED_PROTOCOLS = new Set(["https:", "http:", "mailto:"]);

// Matches C0 controls (\x00-\x1f), DEL (\x7f), and C1 controls (\x80-\x9f)
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f-\u009f]/;

// Matches zero-width / bidi spoofing characters in URLs
const INVISIBLE_FORMAT_RE = /[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]/;

/**
 * Validates and returns a normalized safe href (`https:`, `http:`, or `mailto:`),
 * or `null` if the URL is unsafe or malformed.
 */
export function sanitizeHref(url: string): string | null {
  if (typeof url !== "string") {
    return null;
  }

  // Reject any control or invisible formatting characters BEFORE trimming
  // so `java\tscript:alert(1)` or `\x01javascript:alert(1)` is never accepted.
  if (CONTROL_CHAR_RE.test(url) || INVISIBLE_FORMAT_RE.test(url)) {
    return null;
  }

  const trimmed = url.trim();
  if (!trimmed) {
    return null;
  }

  // Explicitly reject protocol-relative and backslash-prefixed URLs
  if (trimmed.startsWith("//") || trimmed.startsWith("\\\\") || trimmed.startsWith("/\\") || trimmed.startsWith("\\/")) {
    return null;
  }

  // Reject backslashes before host/path normalization tricks (e.g. https:\\evil.com)
  if (/^https?:[^/]/i.test(trimmed) || /^https?:\/[^/]/i.test(trimmed) || /^https?:\\/i.test(trimmed)) {
    return null;
  }

  let parsed: URL;
  try {
    // Parse WITHOUT a base URL so relative paths and protocol-relative URLs fail.
    parsed = new URL(trimmed);
  } catch {
    return null;
  }

  if (!ALLOWED_PROTOCOLS.has(parsed.protocol)) {
    return null;
  }

  if (parsed.protocol === "http:" || parsed.protocol === "https:") {
    // Require explicit `http://` or `https://` prefix and a non-empty host
    if (!/^https?:\/\//i.test(trimmed)) {
      return null;
    }
    if (!parsed.hostname) {
      return null;
    }
    return parsed.href;
  }

  // mailto: — require a non-empty address or query target after `mailto:`
  const afterScheme = trimmed.slice("mailto:".length).trim();
  if (!afterScheme || afterScheme.startsWith("//")) {
    return null;
  }

  return parsed.href;
}

/**
 * Returns true if and only if `url` is a valid, safe `https:`, `http:`, or `mailto:` URL.
 */
export function isSafeLinkUrl(url: string): boolean {
  return sanitizeHref(url) !== null;
}
