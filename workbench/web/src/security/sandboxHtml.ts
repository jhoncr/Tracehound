/**
 * Byte-0 CSP HTML/SVG srcDoc sanitizer & sandbox policy for AI Workbench.
 *
 * Security invariants (TRD §4.3):
 * - NEVER allow `allow-same-origin`, `allow-top-navigation`, `allow-popups`,
 *   or `allow-forms` on artifact preview iframes.
 * - Default Safe Preview uses `sandbox=""` (all capabilities disabled).
 * - Opt-in Interactive Preview uses `sandbox="allow-scripts"` (opaque `null` origin).
 * - Strip untrusted `<meta http-equiv="Content-Security-Policy">`, `<base>`,
 *   and leading `<!doctype>` before prepending our strict CSP meta tag at byte 0.
 */

export const INTERACTIVE_HTML_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none';";

export const STATIC_HTML_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none';";

/**
 * Returns the strict iframe `sandbox` attribute value.
 * Safe Preview (default): `""`
 * Interactive Preview (opt-in): `"allow-scripts"` — NEVER `allow-same-origin`.
 */
export function getIframeSandboxAttr(interactive: boolean): "" | "allow-scripts" {
  return interactive ? "allow-scripts" : "";
}

/**
 * Strips leading BOM/DOCTYPE declarations, untrusted CSP `<meta>` tags, and
 * `<base>` tags so attacker markup cannot weaken our injected CSP or hijack
 * relative URL resolution.
 */
function sanitizeUntrustedMarkup(rawMarkup: string): string {
  // Strip UTF-8 BOM if present
  let cleaned = rawMarkup.replace(/^\uFEFF+/, "");

  // Strip any untrusted <meta ... http-equiv="Content-Security-Policy..." ...>
  cleaned = cleaned.replace(
    /<meta\b[^>]*\bhttp-equiv\s*=\s*(?:"[^"]*content-security-policy[^"]*"|'[^']*content-security-policy[^']*'|[^\s>]*content-security-policy[^\s>]*)[^>]*>/gi,
    ""
  );

  // Strip any <base ...> tags
  cleaned = cleaned.replace(/<base\b[^>]*>/gi, "");

  // Strip any leading <!doctype ...> declarations (including repeated ones)
  cleaned = cleaned.replace(/^(?:\s*<!doctype\b[^>]*>)+/gi, "");

  return cleaned;
}

/**
 * Builds a complete, byte-0 CSP-hardened `srcDoc` string for rendering
 * untrusted HTML or SVG artifacts inside a sandboxed iframe.
 *
 * Emits `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" ...>`
 * starting at byte 0 before any untrusted bytes so the HTML5 parser activates
 * our CSP prior to encountering any attacker tags or comments.
 */
export function buildSandboxedSrcDoc(
  rawMarkup: string,
  kind: "html" | "svg",
  interactive: boolean
): string {
  const csp = interactive ? INTERACTIVE_HTML_CSP : STATIC_HTML_CSP;
  const byte0Header = `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}">`;
  const cleaned = sanitizeUntrustedMarkup(rawMarkup ?? "");

  if (kind === "svg") {
    return [
      byte0Header,
      "<html>",
      "<head>",
      "<style>html,body{margin:0;padding:12px;background:#ffffff;display:flex;align-items:center;justify-content:center;min-height:100%;box-sizing:border-box;}svg{max-width:100%;height:auto;}</style>",
      "</head>",
      "<body>",
      cleaned,
      "</body>",
      "</html>",
    ].join("\n");
  }

  // If the untrusted document already has structural tags, keep byte-0 header immediately ahead of it
  if (/<html\b|<head\b|<body\b/i.test(cleaned)) {
    return `${byte0Header}\n${cleaned}`;
  }

  return [
    byte0Header,
    "<html>",
    "<head>",
    "<style>body{margin:16px;font-family:system-ui,-apple-system,sans-serif;color:#0f172a;background:#ffffff;}</style>",
    "</head>",
    "<body>",
    cleaned,
    "</body>",
    "</html>",
  ].join("\n");
}
