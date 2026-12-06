import { describe, expect, it } from "vitest";
import {
  INTERACTIVE_HTML_CSP,
  STATIC_HTML_CSP,
  buildSandboxedSrcDoc,
  getIframeSandboxAttr,
} from "../security/sandboxHtml";
import { isSafeLinkUrl, sanitizeHref } from "../security/safeMarkdown";

describe("sandboxHtml security primitives", () => {
  it("enforces strict iframe sandbox attributes and NEVER allows allow-same-origin", () => {
    expect(getIframeSandboxAttr(false)).toBe("");
    expect(getIframeSandboxAttr(true)).toBe("allow-scripts");
    expect(getIframeSandboxAttr(true)).not.toContain("allow-same-origin");
    expect(getIframeSandboxAttr(true)).not.toContain("allow-top-navigation");
    expect(getIframeSandboxAttr(true)).not.toContain("allow-popups");
    expect(getIframeSandboxAttr(true)).not.toContain("allow-forms");
  });

  it("emits byte-0 DOCTYPE + charset + strict CSP before any untrusted HTML", () => {
    const raw = `<!-- <head> --><script>alert(1)</script><p>Hello</p>`;
    const safeDoc = buildSandboxedSrcDoc(raw, "html", false);
    const expectedPrefix = `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${STATIC_HTML_CSP}">`;

    expect(safeDoc.startsWith(expectedPrefix)).toBe(true);
    expect(safeDoc.indexOf("Content-Security-Policy")).toBeLessThan(safeDoc.indexOf("<script>"));
    expect(STATIC_HTML_CSP).not.toContain("script-src");
    expect(STATIC_HTML_CSP).toContain("default-src 'none'");
    expect(STATIC_HTML_CSP).toContain("connect-src 'none'");
    expect(STATIC_HTML_CSP).toContain("base-uri 'none'");
    expect(STATIC_HTML_CSP).toContain("form-action 'none'");
  });

  it("uses INTERACTIVE_HTML_CSP when interactive mode is opted in", () => {
    const raw = `<div><button onclick="x()">Run</button></div>`;
    const interactiveDoc = buildSandboxedSrcDoc(raw, "html", true);
    const expectedPrefix = `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${INTERACTIVE_HTML_CSP}">`;

    expect(interactiveDoc.startsWith(expectedPrefix)).toBe(true);
    expect(INTERACTIVE_HTML_CSP).toContain("script-src 'unsafe-inline'");
    expect(INTERACTIVE_HTML_CSP).toContain("connect-src 'none'");
    expect(INTERACTIVE_HTML_CSP).toContain("form-action 'none'");
    expect(INTERACTIVE_HTML_CSP).toContain("base-uri 'none'");
  });

  it("strips untrusted CSP meta tags, base tags, BOM, and leading DOCTYPEs", () => {
    const hostile = [
      "\uFEFF",
      "<!DOCTYPE html>",
      "<!doctype HTML PUBLIC '-//W3C//DTD HTML 4.01//EN'>",
      "<html><head>",
      '<meta http-equiv="Content-Security-Policy" content="default-src * \'unsafe-inline\' \'unsafe-eval\'">',
      "<meta http-equiv='content-security-policy-report-only' content='connect-src *'>",
      "<meta name=x http-equiv=Content-Security-Policy content=default-src:*>",
      '<base href="https://evil.example/hijack/">',
      '<BASE target="_top">',
      "</head><body><h1>Report</h1></body></html>",
    ].join("\n");

    const wrapped = buildSandboxedSrcDoc(hostile, "html", false);

    // Byte 0 invariant
    expect(wrapped.startsWith(`<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${STATIC_HTML_CSP}">`)).toBe(true);
    // Only our single injected CSP meta tag survives
    const cspMatches = wrapped.match(/content-security-policy/gi) ?? [];
    expect(cspMatches).toHaveLength(1);
    expect(wrapped).not.toMatch(/<base\b/i);
    expect(wrapped).not.toContain("evil.example");
    expect(wrapped).toContain("<h1>Report</h1>");
  });

  it("wraps SVG artifacts safely with byte-0 CSP", () => {
    const svg = `<svg xmlns="http://www.w3.org/2000/svg"><base href="https://evil.example/"><circle r="10"/></svg>`;
    const wrapped = buildSandboxedSrcDoc(svg, "svg", false);

    expect(wrapped.startsWith(`<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${STATIC_HTML_CSP}">`)).toBe(true);
    expect(wrapped).not.toMatch(/<base\b/i);
    expect(wrapped).toContain("<circle r=\"10\"/>");
  });
});

describe("safeMarkdown URL allowlist", () => {
  it("allows https, http, and mailto URLs", () => {
    const allowed = [
      "https://jira.corp.internal/browse/ENG-1234",
      "http://10.24.0.5:8000/docs/runbook?tab=2#section",
      "HTTPS://CONFLUENCE.CORP.INTERNAL/display/SRE/RCA",
      "mailto:oncall@corp.internal",
      "mailto:sre-team@corp.internal?subject=Incident%20RCA",
      "  https://github.corp.internal/org/repo/pull/42  ",
    ];

    for (const url of allowed) {
      expect(isSafeLinkUrl(url), `expected allowed: ${url}`).toBe(true);
      expect(sanitizeHref(url)).not.toBeNull();
    }
  });

  it("blocks javascript, data, vbscript, file, blob, control chars, and protocol-relative bypasses", () => {
    const blocked = [
      "",
      "   ",
      "javascript:alert(1)",
      "JAVASCRIPT:alert(document.cookie)",
      "java\tscript:alert(1)",
      "java\nscript:alert(1)",
      "java\rscript:alert(1)",
      "\x00javascript:alert(1)",
      "\x01javascript:alert(1)",
      "\u200bjavascript:alert(1)",
      "data:text/html,<script>alert(1)</script>",
      "data:image/svg+xml;base64,PHN2Zz4=",
      "vbscript:msgbox(1)",
      "file:///etc/passwd",
      "blob:https://workbench.corp.internal/1234",
      "ftp://files.corp.internal/secret",
      "//evil.example/phish",
      "///evil.example/phish",
      "\\\\evil.example\\share",
      "/\\evil.example",
      "/relative/path",
      "#anchor-only",
      "https:evil.example",
      "http:/evil.example",
      "https:\\\\evil.example",
      "https://corp.internal/path\x00evil",
      "https://corp.internal/path\r\nSet-Cookie: a=b",
      "mailto:",
      "mailto:   ",
      "mailto://evil.example",
    ];

    for (const url of blocked) {
      expect(isSafeLinkUrl(url), `expected blocked: ${JSON.stringify(url)}`).toBe(false);
      expect(sanitizeHref(url), `expected null: ${JSON.stringify(url)}`).toBeNull();
    }
  });
});
