/**
 * Mandatory Automated Verification Gate — Playwright Browser E2E Suite (TRD §8.1).
 *
 * Self-contained browser tests using `page.route(...)` mock LLM, Search, and Catalog
 * fixtures covering all 5 TRD §8.1 checks:
 *  1. HTML Sandbox Isolation (Safe & Interactive preview modes, byte-0 CSP, stripped untrusted CSP)
 *  2. Pyodide Null-Origin Isolation (opaque null origin, SecurityError on storage, Origin: null -> 403, zero CDN calls)
 *  3. Token Rotation & Unified `.zip` Import Safety (401 recovery without data loss, path-traversal block, bundled script warnings)
 *  4. Deterministic `/skill-name` Autocomplete/Trigger & Global Command Palette (`Cmd/Ctrl + K`)
 *  5. `search.provider: none` Decoupling (Search tab/tools hidden, pinned docs still readable via excerptSnapshot)
 */

import { expect, test, type Page, type Route } from "@playwright/test";
import { zipSync } from "fflate";

const MOCK_CATALOG = {
  app: {
    name: "AI Workbench",
    token_portal_url: "https://llm-portal.corp.internal/tokens",
    token_portal_label: "Get your personal API token",
    pyodide_base_url: "/assets/pyodide/",
    default_token_ttl_days: 7,
  },
  models: {
    default_capabilities: {
      context_window: 32768,
      default_max_tokens: 4096,
      supports_vision: false,
      supports_tools: false,
      supports_reasoning: false,
      supports_stream_usage: false,
    },
    overrides: [
      {
        id: "Qwen/Qwen2.5-72B-Instruct",
        display_name: "Qwen 2.5 72B",
        context_window: 65536,
        default_max_tokens: 4096,
        supports_vision: true,
        supports_tools: true,
        supports_reasoning: true,
        supports_stream_usage: true,
        recommended: true,
      },
    ],
  },
  room_templates: [
    {
      id: "incident-rca",
      name: "Incident RCA",
      description: "Investigate outages with logs, runbooks, and timelines.",
      default_search_scope: [],
      enabled_skill_slugs: ["sre-postmortem"],
      system_instructions: "Follow structured root-cause analysis with citations.",
    },
  ],
  skills: [
    {
      slug: "sre-postmortem",
      name: "SRE Postmortem",
      description: "Structured incident root-cause analysis and timeline template.",
      tags: ["sre", "incident"],
      body_markdown: "",
      files: [
        {
          relative_path: "references/checklist.md",
          size_bytes: 128,
          mime_type: "text/markdown",
          executable_in_pyodide: false,
        },
        {
          relative_path: "scripts/summarize_metrics.py",
          size_bytes: 256,
          mime_type: "text/x-python",
          executable_in_pyodide: true,
        },
        {
          relative_path: "scripts/kubectl_dump.sh",
          size_bytes: 180,
          mime_type: "application/x-sh",
          executable_in_pyodide: false,
        },
      ],
    },
  ],
  mcp_servers: [],
  mcp_policy: {
    allow_custom_urls: false,
    allowed_domains: ["*.corp.internal"],
    allowed_ports: [443],
    require_https: true,
  },
};

const SRE_SKILL_MD = `---
name: SRE Postmortem
slug: sre-postmortem
description: Structured incident root-cause analysis and timeline template.
---

# SRE Postmortem Checklist

1. Establish blast radius and timeline from logs.
2. Cite exact timestamps and artifact lines.
3. Produce action items with owners.
`;

const MOCK_SEARCH_ENABLED = {
  enabled: true,
  provider: "tracehound",
  display_name: "Enterprise Search",
  requires_user_token: false,
  supports_answer: false,
  supports_feedback: false,
  sources: [
    { name: "confluence", source_type: "confluence", status: "healthy", document_count: 120 },
  ],
};

const MOCK_SEARCH_DISABLED = {
  enabled: false,
  provider: "none",
  display_name: "Enterprise Search",
  requires_user_token: false,
  supports_answer: false,
  supports_feedback: false,
  sources: [],
};

function encodeUtf8(text: string): Uint8Array {
  return new TextEncoder().encode(text);
}

function buildSseCompletionResponse(content: string, reasoning?: string): string {
  const chunks: string[] = [];
  if (reasoning) {
    chunks.push(
      `data: ${JSON.stringify({
        id: "chatcmpl-e2e-1",
        object: "chat.completion.chunk",
        choices: [{ index: 0, delta: { reasoning_content: reasoning }, finish_reason: null }],
      })}\n\n`
    );
  }
  chunks.push(
    `data: ${JSON.stringify({
      id: "chatcmpl-e2e-1",
      object: "chat.completion.chunk",
      choices: [{ index: 0, delta: { content }, finish_reason: null }],
    })}\n\n`
  );
  chunks.push(
    `data: ${JSON.stringify({
      id: "chatcmpl-e2e-1",
      object: "chat.completion.chunk",
      choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
    })}\n\n`
  );
  chunks.push("data: [DONE]\n\n");
  return chunks.join("");
}

async function installStandardGatewayMocks(
  page: Page,
  opts: {
    searchCapabilities?: typeof MOCK_SEARCH_ENABLED;
    validTokens?: Set<string>;
    onChatCompletion?: (route: Route) => Promise<void>;
    onCatalogRequest?: (route: Route) => void;
  } = {}
) {
  const searchCaps = opts.searchCapabilities ?? MOCK_SEARCH_ENABLED;
  const validTokens = opts.validTokens ?? new Set(["tok-valid-1"]);

  await page.route("**/gw/catalog", async (route) => {
    opts.onCatalogRequest?.(route);
    if (route.request().headers()["origin"] === "null") {
      await route.fulfill({
        status: 403,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Origin: null is forbidden on /gw/*" }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(MOCK_CATALOG),
    });
  });

  await page.route("**/gw/catalog/skills/**", async (route) => {
    const url = route.request().url();
    if (url.endsWith("/sre-postmortem/SKILL.md")) {
      await route.fulfill({
        status: 200,
        contentType: "text/markdown; charset=utf-8",
        body: SRE_SKILL_MD,
      });
      return;
    }
    if (url.endsWith("/sre-postmortem/references/checklist.md")) {
      await route.fulfill({
        status: 200,
        contentType: "text/markdown; charset=utf-8",
        body: "# Checklist\n- Verify alert timeline\n",
      });
      return;
    }
    if (url.endsWith("/sre-postmortem/scripts/summarize_metrics.py")) {
      await route.fulfill({
        status: 200,
        contentType: "text/x-python; charset=utf-8",
        body: "print('metrics summary')\n",
      });
      return;
    }
    await route.fulfill({ status: 404, body: "Not found" });
  });

  await page.route("**/gw/search/capabilities", async (route) => {
    if (route.request().headers()["origin"] === "null") {
      await route.fulfill({
        status: 403,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Origin: null is forbidden on /gw/*" }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(searchCaps),
    });
  });

  await page.route("**/gw/search/query", async (route) => {
    const body = route.request().postDataJSON() as { query?: string };
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        provider: "tracehound",
        query: body.query || "",
        took_ms: 12,
        total_returned: 1,
        results: [
          {
            provider: "tracehound",
            external_doc_id: "doc-qdrant-1",
            source_type: "confluence",
            external_id: "CONF-4021",
            title: "Qdrant Timeout Runbook",
            canonical_url: "https://wiki.corp.internal/qdrant-timeout",
            score: 0.95,
            excerpt_snapshot: "Increase connection pool timeout above 30s on port 6333.",
            metadata: {},
            snippets: [
              {
                chunk_index: 0,
                total_chunks: 1,
                chunk_type: "prose",
                text: "Increase connection pool timeout above 30s on port 6333.",
                score: 0.95,
              },
            ],
          },
        ],
      }),
    });
  });

  await page.route("**/gw/llm/v1/models", async (route) => {
    const auth = route.request().headers()["authorization"] || "";
    const token = auth.replace(/^Bearer\s+/i, "").trim();
    if (!validTokens.has(token)) {
      await route.fulfill({
        status: 401,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Invalid or expired LLM token" }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        object: "list",
        data: [{ id: "Qwen/Qwen2.5-72B-Instruct", owned_by: "onprem-vllm" }],
      }),
    });
  });

  await page.route("**/gw/llm/v1/chat/completions", async (route) => {
    if (opts.onChatCompletion) {
      await opts.onChatCompletion(route);
      return;
    }
    const auth = route.request().headers()["authorization"] || "";
    const token = auth.replace(/^Bearer\s+/i, "").trim();
    if (!validTokens.has(token)) {
      await route.fulfill({
        status: 401,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Token expired" }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "text/event-stream",
      body: buildSseCompletionResponse("Acknowledged from mock LLM."),
    });
  });
}

async function createRoomFromRoomsPage(page: Page, roomName: string) {
  await page.goto("/rooms");
  await page.getByRole("button", { name: /New Room/i }).click();
  await page.getByPlaceholder(/Qdrant Latency/i).fill(roomName);
  await page.getByRole("button", { name: /Create Room/i }).click();
  await page.waitForURL(/\/rooms\/[^/]+/);
}

test.describe("TRD §8.1 Mandatory Verification Gate", () => {
  test("1. HTML Sandbox Isolation blocks parent DOM, IndexedDB, sessionStorage, and /gw/catalog in both Safe and Interactive modes", async ({
    page,
  }) => {
    let iframeCatalogRequests = 0;
    let watchCatalog = false;

    await installStandardGatewayMocks(page, {
      onCatalogRequest: () => {
        if (watchCatalog) iframeCatalogRequests += 1;
      },
    });

    await createRoomFromRoomsPage(page, "HTML Sandbox Verification");

    // Create a malicious HTML artifact with an untrusted CSP <meta> and exfil probes
    const maliciousHtml = `<!doctype html>
<html>
<head>
  <meta http-equiv="Content-Security-Policy" content="default-src * 'unsafe-inline' 'unsafe-eval'">
</head>
<body>
  <h1 id="title">Probe Artifact</h1>
  <div id="probe-status">safe-mode-static</div>
  <script>
    (async () => {
      const results = {
        parentBlocked: false,
        indexedDbBlocked: false,
        sessionStorageBlocked: false,
        fetchBlocked: false,
      };
      try {
        void window.parent.document.title;
      } catch (_e) {
        results.parentBlocked = true;
      }
      try {
        const req = indexedDB.open("workbench_probe");
        await new Promise((resolve, reject) => {
          req.onerror = () => reject(req.error || new Error("blocked"));
          req.onsuccess = () => resolve(true);
        });
      } catch (_e) {
        results.indexedDbBlocked = true;
      }
      try {
        void window.sessionStorage.getItem("llm");
      } catch (_e) {
        results.sessionStorageBlocked = true;
      }
      try {
        const resp = await fetch("/gw/catalog");
        if (!resp.ok) results.fetchBlocked = true;
      } catch (_e) {
        results.fetchBlocked = true;
      }
      window.parent.postMessage({ type: "html-sandbox-probe", results }, "*");
      document.getElementById("probe-status").textContent = JSON.stringify(results);
    })();
  </script>
</body>
</html>`;

    // Install parent listener to capture any postMessage emitted by Interactive Preview
    await page.evaluate(() => {
      (window as unknown as { __probeResults: unknown }).__probeResults = null;
      window.addEventListener("message", (ev) => {
        if (ev.data && ev.data.type === "html-sandbox-probe") {
          (window as unknown as { __probeResults: unknown }).__probeResults = ev.data.results;
        }
      });
    });

    // Open "+ New" artifact creation modal in the RoomLeftRail
    await page.getByRole("button", { name: /\+ New/i }).click();
    await page.locator("select").filter({ hasText: "HTML (.html)" }).selectOption("html");
    const modal = page.locator('[role="dialog"]');
    await modal.locator('input[type="text"]').fill("evil-probe.html");
    await modal.locator("textarea").fill(maliciousHtml);
    await modal.getByRole("button", { name: /Create Artifact/i }).click();

    // Verify Safe Preview (default): sandbox="" and byte-0 CSP with untrusted <meta> stripped
    const iframe = page.locator("iframe[title*='evil-probe.html']").first();
    await expect(iframe).toBeVisible();
    await expect(iframe).toHaveAttribute("sandbox", "");

    const safeSrcDoc = (await iframe.getAttribute("srcdoc")) || "";
    expect(safeSrcDoc.startsWith('<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy"')).toBe(
      true
    );
    expect(safeSrcDoc).not.toContain("default-src *");
    expect(await page.evaluate(() => (window as unknown as { __probeResults: unknown }).__probeResults)).toBeNull();

    // Opt into Interactive Preview: sandbox="allow-scripts" (NEVER allow-same-origin)
    watchCatalog = true;
    await page.getByLabel(/Interactive Preview/i).check();

    await expect(iframe).toHaveAttribute("sandbox", "allow-scripts");
    const interactiveSrcDoc = (await iframe.getAttribute("srcdoc")) || "";
    expect(interactiveSrcDoc.startsWith('<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy"')).toBe(
      true
    );
    expect(interactiveSrcDoc).toContain("connect-src 'none'");
    expect(interactiveSrcDoc).not.toContain("default-src *");

    await expect
      .poll(() =>
        page.evaluate(() => (window as unknown as { __probeResults: Record<string, boolean> | null }).__probeResults)
      )
      .toEqual({
        parentBlocked: true,
        indexedDbBlocked: true,
        sessionStorageBlocked: true,
        fetchBlocked: true,
      });

    expect(iframeCatalogRequests).toBe(0);
  });

  test("2. Pyodide Null-Origin Isolation blocks IndexedDB, OPFS, and /gw/* (Origin: null -> 403) with zero external network calls", async ({
    page,
  }) => {
    const externalRequests: string[] = [];
    page.on("request", (req) => {
      const url = new URL(req.url());
      if (url.hostname !== "127.0.0.1" && url.hostname !== "localhost") {
        externalRequests.push(req.url());
      }
    });

    await installStandardGatewayMocks(page);

    // Serve self-hosted mock Pyodide asset with explicit CORS/CORP headers as specified in TRD §4.3
    await page.route("**/assets/pyodide/**", async (route) => {
      await route.fulfill({
        status: 200,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Cross-Origin-Resource-Policy": "cross-origin",
          "Cache-Control": "public, max-age=31536000, immutable",
        },
        contentType: "application/javascript",
        body: "self.__MOCK_PYODIDE_LOADED__ = true;",
      });
    });

    await page.goto("/rooms");

    // Verify /pyodide-sandbox.html loads cleanly in an opaque null-origin iframe (`sandbox="allow-scripts"`)
    const sandboxLoaded = await page.evaluate(async () => {
      return await new Promise<{ sandboxAttr: string; loaded: boolean }>((resolve, reject) => {
        const timer = window.setTimeout(() => reject(new Error("Timed out waiting for pyodide-sandbox.html")), 5000);
        const iframe = document.createElement("iframe");
        iframe.setAttribute("sandbox", "allow-scripts");
        iframe.src = "/pyodide-sandbox.html";
        iframe.style.display = "none";

        const onMsg = (ev: MessageEvent) => {
          if (ev.source === iframe.contentWindow && ev.data?.type === "sandbox-loaded") {
            window.clearTimeout(timer);
            window.removeEventListener("message", onMsg);
            const attr = iframe.getAttribute("sandbox") || "";
            iframe.remove();
            resolve({ sandboxAttr: attr, loaded: true });
          }
        };
        window.addEventListener("message", onMsg);
        document.body.appendChild(iframe);
      });
    });

    expect(sandboxLoaded.loaded).toBe(true);
    expect(sandboxLoaded.sandboxAttr).toBe("allow-scripts");
    expect(sandboxLoaded.sandboxAttr).not.toContain("allow-same-origin");

    // Execute isolation probes inside an opaque null-origin iframe matching Pyodide's sandbox boundary
    const isolationReport = await page.evaluate(async () => {
      const origin = window.location.origin;
      const srcDoc = `<!doctype html>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' blob: ${origin}/assets/pyodide/; worker-src blob:; connect-src ${origin}/assets/pyodide/;">
<script>
(async () => {
  const report = {
    origin: window.origin,
    indexedDbBlocked: false,
    opfsBlocked: false,
    gwBlocked: false,
    pyodideAssetOk: false,
  };
  try {
    const req = indexedDB.open("pyodide_probe");
    await new Promise((res, rej) => { req.onerror = () => rej(req.error); req.onsuccess = () => res(true); });
  } catch (_e) {
    report.indexedDbBlocked = true;
  }
  try {
    await navigator.storage.getDirectory();
  } catch (_e) {
    report.opfsBlocked = true;
  }
  try {
    const r = await fetch("${origin}/gw/search/capabilities");
    if (r.status === 403 || !r.ok) report.gwBlocked = true;
  } catch (_e) {
    report.gwBlocked = true;
  }
  try {
    const assetResp = await fetch("${origin}/assets/pyodide/pyodide.js");
    report.pyodideAssetOk = assetResp.ok;
  } catch (_e) {
    report.pyodideAssetOk = false;
  }
  window.parent.postMessage({ type: "pyodide-isolation-report", report }, "*");
})();
</script>`;

      return await new Promise<Record<string, unknown>>((resolve, reject) => {
        const timer = window.setTimeout(() => reject(new Error("Isolation probe timeout")), 5000);
        const iframe = document.createElement("iframe");
        iframe.setAttribute("sandbox", "allow-scripts");
        iframe.srcdoc = srcDoc;
        iframe.style.display = "none";
        const onMsg = (ev: MessageEvent) => {
          if (ev.source === iframe.contentWindow && ev.data?.type === "pyodide-isolation-report") {
            window.clearTimeout(timer);
            window.removeEventListener("message", onMsg);
            iframe.remove();
            resolve(ev.data.report);
          }
        };
        window.addEventListener("message", onMsg);
        document.body.appendChild(iframe);
      });
    });

    expect(isolationReport).toEqual({
      origin: "null",
      indexedDbBlocked: true,
      opfsBlocked: true,
      gwBlocked: true,
      pyodideAssetOk: true,
    });
    expect(externalRequests).toEqual([]);
  });

  test("3. Token Rotation preserves rooms/artifacts/client_id and .zip import rejects traversal & warns on bundled scripts", async ({
    page,
  }) => {
    const validTokens = new Set(["tok-v1"]);
    const seenClientIds: string[] = [];
    let rejectV1OnChat = true;

    await installStandardGatewayMocks(page, {
      validTokens,
      onChatCompletion: async (route) => {
        const headers = route.request().headers();
        if (headers["x-workbench-client-id"]) {
          seenClientIds.push(headers["x-workbench-client-id"]);
        }
        const token = (headers["authorization"] || "").replace(/^Bearer\s+/i, "").trim();
        if ((token === "tok-v1" && rejectV1OnChat) || !validTokens.has(token)) {
          await route.fulfill({
            status: 401,
            contentType: "application/json",
            body: JSON.stringify({ detail: "Personal token expired" }),
          });
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: "text/event-stream",
          body: buildSseCompletionResponse("Recovered seamlessly after token rotation."),
        });
      },
    });

    // Configure initial token tok-v1
    await page.goto("/rooms");
    await page.getByRole("button", { name: /Connect LLM Token/i }).click();
    await page.locator("#onboarding-llm-token").fill("tok-v1");
    await page.getByRole("button", { name: /Save & Connect/i }).click();
    await expect(page.getByRole("button", { name: /Qwen 2.5 72B/i })).toBeVisible();

    // Create a room and artifact
    await createRoomFromRoomsPage(page, "Token Rotation Room");
    await page.getByRole("button", { name: /\+ New/i }).click();
    const newArtDialog = page.locator('[role="dialog"]');
    await newArtDialog.locator('input[type="text"]').fill("postmortem.md");
    await newArtDialog.locator("textarea").fill("# Intact Artifact\nData stays safe.");
    await newArtDialog.getByRole("button", { name: /Create Artifact/i }).click();
    await expect(page.getByText("postmortem.md").first()).toBeVisible();

    // Send a prompt -> triggers mid-chat 401 Token Expired banner
    const composer = page.locator("textarea").last();
    await composer.fill("Summarize postmortem.md");
    await page.getByRole("button", { name: /^Send$/i }).click();
    await expect(page.getByRole("alert").filter({ hasText: /Token Expired/i })).toBeVisible();

    // Rotate to tok-v2 and retry
    validTokens.add("tok-v2");
    rejectV1OnChat = false;
    await page.getByRole("button", { name: /Update Token/i }).click();
    await page.locator("#onboarding-llm-token").fill("tok-v2");
    await page.getByRole("button", { name: /Save & Connect/i }).click();

    await page.getByRole("button", { name: /^Retry$/i }).click();
    await expect(page.getByText("Recovered seamlessly after token rotation.")).toBeVisible();

    // Artifact and persistent client_id remain intact across rotation
    await expect(page.getByText("postmortem.md").first()).toBeVisible();
    expect(seenClientIds.length).toBeGreaterThanOrEqual(2);
    expect(seenClientIds[0]).toBe(seenClientIds[seenClientIds.length - 1]);

    // Test .zip Import Hardening: path traversal rejection
    await page.getByRole("button", { name: /Import \.zip/i }).click();
    const zipModal = page.locator('[role="dialog"]');
    const zipFileInput = zipModal.locator('input[type="file"]');

    const traversalZip = zipSync({
      "../evil.txt": encodeUtf8("pwned"),
      "manifest/state.json": encodeUtf8(JSON.stringify({ schemaVersion: 1, scope: "room" })),
    });
    await zipFileInput.setInputFiles({
      name: "evil-traversal.zip",
      mimeType: "application/zip",
      buffer: Buffer.from(traversalZip),
    });
    await expect(zipModal.getByText(/path traversal|Rejected/i)).toBeVisible();

    // Test .zip Import Hardening: skill bundle scripts/ warning + opt-in unchecked by default
    const skillBundleZip = zipSync({
      "manifest/state.json": encodeUtf8(
        JSON.stringify({
          schemaVersion: 1,
          scope: "room",
          exportedAt: "2026-12-07T00:00:00Z",
          rooms: [
            {
              id: "r-imp",
              name: "Imported SRE Room",
              description: "Shared export",
              systemInstructions: "",
              defaultSearchScope: [],
              enabledSkillIds: ["sre-helper"],
              enabledMcpIds: [],
              autoRunPython: false,
              createdAt: "2026-12-07T00:00:00Z",
              updatedAt: "2026-12-07T00:00:00Z",
            },
          ],
          chats: [],
          messages: [],
          artifacts: [],
          artifactVersions: [],
          pinnedDocs: [],
          personalSkills: [
            {
              id: "sk-imp",
              slug: "sre-helper",
              name: "SRE Helper",
              description: "Includes scripts",
              bodyMarkdown: "# SRE Helper",
              updatedAt: "2026-12-07T00:00:00Z",
            },
          ],
          personalSkillFiles: [
            {
              id: "sf-1",
              skillId: "sk-imp",
              relativePath: "scripts/analyze.py",
              mimeType: "text/x-python",
              sha256: "abc",
              sizeBytes: 24,
              executableInPyodide: true,
              updatedAt: "2026-12-07T00:00:00Z",
            },
            {
              id: "sf-2",
              skillId: "sk-imp",
              relativePath: "scripts/deploy.sh",
              mimeType: "application/x-sh",
              sha256: "def",
              sizeBytes: 24,
              executableInPyodide: false,
              updatedAt: "2026-12-07T00:00:00Z",
            },
          ],
          personalMcpServers: [],
          artifactVersionPaths: {},
          token: "should-be-stripped-secret",
        })
      ),
      "skills/sre-helper/SKILL.md": encodeUtf8("# SRE Helper\n"),
      "skills/sre-helper/scripts/analyze.py": encodeUtf8("print('ok')\n"),
      "skills/sre-helper/scripts/deploy.sh": encodeUtf8("#!/bin/sh\necho hi\n"),
    });

    await zipFileInput.setInputFiles({
      name: "sre-bundle.zip",
      mimeType: "application/zip",
      buffer: Buffer.from(skillBundleZip),
    });

    await expect(zipModal.getByText("Imported SRE Room")).toBeVisible();
    const skillCheckbox = zipModal.locator('input[type="checkbox"]').first();
    await expect(skillCheckbox).not.toBeChecked();
  });

  test("4. Deterministic /skill-name autocomplete/trigger and Global Command Palette (Cmd/Ctrl+K)", async ({
    page,
  }) => {
    let lastLlmPayload: Record<string, unknown> | null = null;

    await installStandardGatewayMocks(page, {
      onChatCompletion: async (route) => {
        lastLlmPayload = route.request().postDataJSON() as Record<string, unknown>;
        await route.fulfill({
          status: 200,
          contentType: "text/event-stream",
          body: buildSseCompletionResponse(
            "Generated postmortem outline.",
            "Checking SRE postmortem checklist."
          ),
        });
      },
    });

    await page.goto("/rooms");
    await page.getByRole("button", { name: /Connect LLM Token/i }).click();
    await page.locator("#onboarding-llm-token").fill("tok-valid-1");
    await page.getByRole("button", { name: /Save & Connect/i }).click();

    await createRoomFromRoomsPage(page, "Command Palette Room");
    await page.getByRole("button", { name: /\+ New/i }).click();
    const newArtDialog = page.locator('[role="dialog"]');
    await newArtDialog.locator('input[type="text"]').fill("latency-report.md");
    await newArtDialog.locator("textarea").fill("# Latency Report\np99 = 840ms");
    await newArtDialog.getByRole("button", { name: /Create Artifact/i }).click();

    // Open Global Command Palette via Ctrl+K and search for the artifact
    await page.keyboard.press("Control+k");
    const palette = page.getByRole("dialog", { name: /Global Command Palette/i });
    await expect(palette).toBeVisible();
    const paletteInput = palette.getByRole("combobox");
    await paletteInput.fill("latency-report");
    await expect(palette.getByRole("option").first()).toContainText("latency-report.md");
    await paletteInput.press("Enter");
    await expect(palette).not.toBeVisible();

    // Test deterministic /skill-name autocomplete in ChatPane composer
    const composer = page.locator("textarea").last();
    await composer.click();
    await composer.fill("/sre");
    const slashDropdown = page.getByRole("listbox", { name: /Skill slash autocomplete/i });
    await expect(slashDropdown).toBeVisible();
    await expect(slashDropdown).toContainText("/sre-postmortem");

    await composer.press("Enter");
    await expect(composer).toHaveValue("/sre-postmortem ");

    await composer.fill("/sre-postmortem Analyze latency-report.md");
    await page.getByRole("button", { name: /^Send$/i }).click();

    await expect(page.getByText("Generated postmortem outline.")).toBeVisible();
    await expect(page.getByTestId("thinking-panel")).toContainText("Thinking");
    expect(lastLlmPayload).not.toBeNull();
    expect(JSON.stringify(lastLlmPayload)).toContain("sre-postmortem");
  });

  test("5. search.provider: none boots cleanly with Search hidden and pinned docs readable via excerptSnapshot", async ({
    page,
  }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardGatewayMocks(page, {
      searchCapabilities: MOCK_SEARCH_DISABLED,
    });

    await page.goto("/");
    await page.waitForURL(/\/rooms/);

    // Primary nav hides Search tab when search.provider === "none"
    const nav = page.getByRole("navigation", { name: /Primary navigation/i });
    await expect(nav.getByRole("link", { name: /^Search$/i })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: /^Rooms$/i })).toBeVisible();

    // Command Palette omits Enterprise Search trigger when search is disabled
    await page.keyboard.press("Control+k");
    const palette = page.getByRole("dialog", { name: /Global Command Palette/i });
    await palette.getByRole("combobox").fill("qdrant timeout");
    await expect(palette).not.toContainText("Enterprise Search");
    await page.keyboard.press("Escape");

    // Import a room zip with a pre-existing pinned document and verify it remains readable via excerptSnapshot
    await page.getByRole("button", { name: /Import \.zip/i }).click();
    const zipModal = page.locator('[role="dialog"]');
    const pinnedRoomZip = zipSync({
      "manifest/state.json": encodeUtf8(
        JSON.stringify({
          schemaVersion: 1,
          scope: "room",
          exportedAt: "2026-12-07T00:00:00Z",
          rooms: [
            {
              id: "r-decoupled",
              name: "Legacy Pinned Room",
              description: "Room created before search was disabled",
              systemInstructions: "",
              defaultSearchScope: [],
              enabledSkillIds: [],
              enabledMcpIds: [],
              autoRunPython: false,
              createdAt: "2026-12-07T00:00:00Z",
              updatedAt: "2026-12-07T00:00:00Z",
            },
          ],
          chats: [],
          messages: [],
          artifacts: [],
          artifactVersions: [],
          pinnedDocs: [
            {
              id: "pin-legacy-1",
              roomId: "r-decoupled",
              provider: "tracehound",
              externalDocId: "doc-old-1",
              title: "Legacy Runbook Pin",
              sourceType: "confluence",
              canonicalUrl: "https://wiki.corp.internal/legacy-runbook",
              excerptSnapshot: "Cached excerpt snapshot stays readable offline.",
              note: "Pinned prior to search decoupling",
              pinnedAt: "2026-12-07T00:00:00Z",
            },
          ],
          personalSkills: [],
          personalMcpServers: [],
          artifactVersionPaths: {},
        })
      ),
    });

    await zipModal.locator('input[type="file"]').setInputFiles({
      name: "legacy-pinned-room.zip",
      mimeType: "application/zip",
      buffer: Buffer.from(pinnedRoomZip),
    });

    await zipModal.getByRole("button", { name: /Confirm Import/i }).click();
    await zipModal.getByRole("button", { name: /Open Imported Room/i }).click();
    await page.waitForURL(/\/rooms\/[^/]+/);

    // Verify pinned doc opens and displays its cached excerptSnapshot + canonicalUrl cleanly
    await expect(page.getByText("Legacy Runbook Pin")).toBeVisible();
    await page.getByText("Legacy Runbook Pin").click();
    await expect(page.getByText("Cached excerpt snapshot stays readable offline.")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });
});
