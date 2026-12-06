export const INTERACTIVE_HTML_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none';";

export const STATIC_HTML_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none';";

/**
 * Returns the strict iframe `sandbox` attribute value per TRD §5.3.
 * Default is `""` (zero permissions). Opt-in interactive mode grants ONLY
 * `allow-scripts` — never `allow-same-origin`, `allow-top-navigation`,
 * `allow-popups`, or `allow-forms`.
 */
export function getIframeSandboxAttr(interactive: boolean): "" | "allow-scripts" {
  return interactive ? "allow-scripts" : "";
}

/**
 * Strips untrusted CSP meta tags, `<base>` tags, and leading DOCTYPE declarations
 * so attacker markup cannot weaken our injected policy or hijack relative URLs.
 */
function sanitizeUntrustedMarkup(rawMarkup: string): string {
  return rawMarkup
    .replace(
      /<meta\b[^>]*http-equiv\s*=\s*["']?\s*content-security-policy\s*["']?[^>]*>/gi,
      ""
    )
    .replace(/<base\b[^>]*>/gi, "")
    .replace(/^\s*<!doctype\b[^>]*>/i, "");
}

/**
 * Builds a complete, CSP-hardened `srcDoc` string for rendering untrusted
 * user or agent HTML / SVG artifacts inside a sandboxed iframe.
 *
 * Emits `<!doctype html>`, `<meta charset="utf-8">`, and our strict CSP
 * `<meta http-equiv="Content-Security-Policy">` at byte 0 BEFORE any untrusted
 * bytes so the HTML5 parser activates CSP before encountering any attacker tag
 * (preventing early `<script>` / `<img src>` / `<!--<head>-->` CSP bypasses).
 */
export function buildSandboxedSrcDoc(
  rawMarkup: string,
  kind: "html" | "svg",
  interactive: boolean
): string {
  const csp = interactive ? INTERACTIVE_HTML_CSP : STATIC_HTML_CSP;
  const cspMetaTag = `<meta http-equiv="Content-Security-Policy" content="${csp}">`;
  const cleaned = sanitizeUntrustedMarkup(rawMarkup);

  if (kind === "svg") {
    return [
      "<!doctype html>",
      '<meta charset="utf-8">',
      cspMetaTag,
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

  // Always emit DOCTYPE + charset + strict CSP at byte 0 before ANY untrusted HTML
  if (/<html\b|<head\b|<body\b/i.test(cleaned)) {
    return ["<!doctype html>", '<meta charset="utf-8">', cspMetaTag, cleaned].join("\n");
  }

  return [
    "<!doctype html>",
    '<meta charset="utf-8">',
    cspMetaTag,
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
