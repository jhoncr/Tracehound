import { describe, expect, it } from "vitest";
import { computeLineDiff, toSideBySideRows } from "../utils/diff";
import { classifyFileForUpload } from "../utils/format";
import {
  buildSandboxedSrcDoc,
  getIframeSandboxAttr,
  INTERACTIVE_HTML_CSP,
  STATIC_HTML_CSP,
} from "../utils/sandboxHtml";
import { SAMPLE_SKILL_TEMPLATE, validateSkillMarkdown } from "../utils/skillFrontmatter";

describe("HTML / SVG Sandbox CSP Guard (TRD §5.3)", () => {
  it("enforces strict empty sandbox by default and only allow-scripts in interactive mode", () => {
    expect(getIframeSandboxAttr(false)).toBe("");
    const interactiveSandbox = getIframeSandboxAttr(true);
    expect(interactiveSandbox).toBe("allow-scripts");
    expect(interactiveSandbox).not.toContain("allow-same-origin");
    expect(interactiveSandbox).not.toContain("allow-top-navigation");
    expect(interactiveSandbox).not.toContain("allow-popups");
    expect(interactiveSandbox).not.toContain("allow-forms");
  });

  it("injects strict CSP meta at byte 0 before early untrusted tags and strips attacker CSP/base tags", () => {
    const malicious = `<!doctype html><img src="https://evil/leak"><script>fetch('https://evil')</script><!--<head>--><head><base href="https://evil.example/"><meta http-equiv="Content-Security-Policy" content="default-src *"></head><body>Hi</body>`;

    const staticDoc = buildSandboxedSrcDoc(malicious, "html", false);
    const cspIdx = staticDoc.indexOf(`<meta http-equiv="Content-Security-Policy" content="${STATIC_HTML_CSP}">`);
    const imgIdx = staticDoc.indexOf('<img src="https://evil/leak">');
    const scriptIdx = staticDoc.indexOf("<script>");

    expect(cspIdx).toBeGreaterThan(-1);
    expect(cspIdx).toBeLessThan(imgIdx);
    expect(cspIdx).toBeLessThan(scriptIdx);
    expect(staticDoc).not.toContain("default-src *");
    expect(staticDoc).not.toContain("<base");
    expect(staticDoc).not.toContain("script-src 'unsafe-inline'");

    const interactiveDoc = buildSandboxedSrcDoc(malicious, "html", true);
    const interactiveCspIdx = interactiveDoc.indexOf(
      `<meta http-equiv="Content-Security-Policy" content="${INTERACTIVE_HTML_CSP}">`
    );
    expect(interactiveCspIdx).toBeGreaterThan(-1);
    expect(interactiveCspIdx).toBeLessThan(interactiveDoc.indexOf("<script>"));
    expect(interactiveDoc).toContain("connect-src 'none'");
    expect(interactiveDoc).not.toContain("<base");
    expect(interactiveDoc).not.toContain("default-src *");
  });

  it("wraps SVG markup in a CSP-hardened HTML document and strips embedded base/CSP tags", () => {
    const svg = `<svg xmlns="http://www.w3.org/2000/svg"><base href="https://evil.example/"><meta http-equiv="Content-Security-Policy" content="default-src *"><circle cx="10" cy="10" r="8"/></svg>`;
    const doc = buildSandboxedSrcDoc(svg, "svg", false);
    const cspIdx = doc.indexOf(STATIC_HTML_CSP);
    const svgIdx = doc.indexOf("<svg");
    expect(cspIdx).toBeGreaterThan(-1);
    expect(cspIdx).toBeLessThan(svgIdx);
    expect(doc).not.toContain("<base");
    expect(doc).not.toContain("default-src *");
  });

  it("classifies image/svg+xml strictly as svg and never as raster image", () => {
    const svgFile = new File(["<svg></svg>"], "diagram.svg", { type: "image/svg+xml" });
    expect(classifyFileForUpload(svgFile)).toEqual({ kind: "svg", mimeType: "image/svg+xml" });

    const pngFile = new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], "shot.png", {
      type: "image/png",
    });
    expect(classifyFileForUpload(pngFile)).toEqual({ kind: "image", mimeType: "image/png" });
  });
});

describe("SKILL.md Frontmatter Validator (TRD §6.4)", () => {
  it("accepts the default template", () => {
    const res = validateSkillMarkdown(SAMPLE_SKILL_TEMPLATE);
    expect(res.valid).toBe(true);
    expect(res.errors).toHaveLength(0);
    expect(res.parsed?.slug).toBe("incident-root-cause-triage");
    expect(res.parsed?.tags).toEqual(["incident", "sre", "triage"]);
  });

  it("rejects invalid slug and overly long descriptions (>300 chars)", () => {
    const bad = `---\nname: Bad Skill\nslug: INVALID_SLUG!\ndescription: ${"a".repeat(305)}\n---\nBody`;
    const res = validateSkillMarkdown(bad);
    expect(res.valid).toBe(false);
    expect(res.errors.some((e) => e.includes("Invalid slug"))).toBe(true);
    expect(res.errors.some((e) => e.includes("maximum 300"))).toBe(true);
  });
});

describe("Artifact Diff Utility", () => {
  it("computes unified and side-by-side line diffs accurately", () => {
    const diff = computeLineDiff("line1\nline2\nline3", "line1\nline2-edited\nline3\nline4");
    expect(diff.some((l) => l.type === "removed" && l.text === "line2")).toBe(true);
    expect(diff.some((l) => l.type === "added" && l.text === "line2-edited")).toBe(true);
    expect(diff.some((l) => l.type === "added" && l.text === "line4")).toBe(true);

    const rows = toSideBySideRows(diff);
    expect(rows.length).toBeGreaterThanOrEqual(4);
  });
});
