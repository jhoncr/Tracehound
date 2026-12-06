import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Mock sibling-worker modules using exact contracts from workbench/CONTRACTS.md
// so ui.test.tsx runs both standalone on this branch and seamlessly once merged.
const copyClipboardMock = vi.fn(async (_text: string) => true);

vi.mock("../utils/exportCopy", () => ({
  copyTextToClipboard: (text: string) => copyClipboardMock(text),
  downloadBlob: vi.fn(),
  formatChatAsShareableSummary: vi.fn(() => "# Summary"),
}));

vi.mock("../security/safeMarkdown", () => ({
  isSafeLinkUrl: (url: string) => {
    try {
      const parsed = new URL(url.trim());
      return parsed.protocol === "https:" || parsed.protocol === "http:" || parsed.protocol === "mailto:";
    } catch {
      return false;
    }
  },
  sanitizeHref: (url: string) => {
    try {
      const parsed = new URL(url.trim());
      if (parsed.protocol === "https:" || parsed.protocol === "http:" || parsed.protocol === "mailto:") {
        return parsed.toString();
      }
      return null;
    } catch {
      return null;
    }
  },
}));

vi.mock("../security/sandboxHtml", () => ({
  STATIC_HTML_CSP: "default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:;",
  INTERACTIVE_HTML_CSP:
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none';",
  getIframeSandboxAttr: (interactive: boolean) => (interactive ? "allow-scripts" : ""),
  buildSandboxedSrcDoc: (rawMarkup: string, kind: "html" | "svg", interactive: boolean) => {
    const csp = interactive
      ? "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none';"
      : "default-src 'none'; style-src 'unsafe-inline';";
    const body = kind === "svg" ? `<div>${rawMarkup}</div>` : rawMarkup;
    return `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}">${body}`;
  },
}));

// Stub sibling imports pulled in transitively by WorkbenchContext.tsx
vi.mock("../api/gatewayClient", async () => {
  const contracts = await import("../types/contracts");
  return {
    GatewayClient: vi.fn(),
    TokenExpiredError: contracts.TokenExpiredError,
    GatewayHttpError: contracts.GatewayHttpError,
  };
});
vi.mock("../storage/deviceLocalStore", () => ({
  createDeviceLocalStore: vi.fn(),
}));
vi.mock("../storage/indexedDbOpfsAdapter", () => ({
  createWorkspaceRepository: vi.fn(),
}));
vi.mock("../storage/roomBm25", () => ({
  RoomSearchManager: vi.fn(),
}));
vi.mock("../security/pyodideSandboxHost", () => ({
  PyodideIframeExecutor: vi.fn(),
}));
vi.mock("../agent/mcpClient", () => ({
  WorkbenchMcpClient: vi.fn(),
}));
vi.mock("../agent/agentLoop", () => ({
  runAgentTurn: vi.fn(),
  reconcileStaleApprovals: vi.fn(async () => 0),
}));

const inspectZipMock = vi.fn();
const importZipMock = vi.fn();
vi.mock("../storage/zipArchive", () => ({
  exportRoomZip: vi.fn(),
  exportWorkspaceZip: vi.fn(),
  inspectZipArchive: (...args: unknown[]) => inspectZipMock(...args),
  importZipArchive: (...args: unknown[]) => importZipMock(...args),
}));

import { AppShell } from "../components/AppShell";
import { ApprovalCard } from "../components/ApprovalCard";
import { LogSnippetViewer } from "../components/LogSnippetViewer";
import { OnboardingModal } from "../components/OnboardingModal";
import { SafeMarkdown } from "../components/SafeMarkdown";
import { ZipImportModal } from "../components/ZipImportModal";
import {
  DEFAULT_PREFERENCES,
  DEFAULT_STORAGE_HEALTH,
  FALLBACK_CATALOG,
  FALLBACK_SEARCH_CAPABILITIES,
  WorkbenchContext,
  mergeDiscoveredModels,
  type WorkbenchContextValue,
} from "../context/WorkbenchContext";
import { SearchPage } from "../pages/SearchPage";
import type { Citation, PendingApproval } from "../types/contracts";
import { computeLineDiff } from "../utils/diff";
import { formatBytes, formatTokenCount } from "../utils/format";
import { ArtifactDiffViewer } from "../viewers/ArtifactDiffViewer";
import { CsvTableViewer } from "../viewers/CsvTableViewer";
import { SandboxedHtmlViewer } from "../viewers/SandboxedHtmlViewer";

// Tell React 18 this test environment supports act()
(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  copyClipboardMock.mockClear();
});

afterEach(async () => {
  await act(async () => {
    root.unmount();
  });
  container.remove();
});

function render(node: React.ReactElement) {
  return act(async () => {
    root.render(node);
  });
}

function setNativeInputValue(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto =
    el instanceof HTMLTextAreaElement
      ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
}

function createMockContext(overrides: Partial<WorkbenchContextValue> = {}): WorkbenchContextValue {
  return {
    deviceStore: {} as WorkbenchContextValue["deviceStore"],
    repo: {} as WorkbenchContextValue["repo"],
    gateway: {} as WorkbenchContextValue["gateway"],
    searchManager: {} as WorkbenchContextValue["searchManager"],
    executor: {} as WorkbenchContextValue["executor"],
    mcpClient: {} as WorkbenchContextValue["mcpClient"],
    booting: false,
    bootstrapError: null,
    clientId: "11111111-2222-3333-4444-555555555555",
    tabSessionId: "tab-1",
    catalog: {
      ...FALLBACK_CATALOG,
      app: {
        ...FALLBACK_CATALOG.app,
        name: "AI Workbench",
        token_portal_url: "https://llm-portal.corp.internal/tokens",
        token_portal_label: "Get your personal API token",
      },
    },
    searchCapabilities: {
      ...FALLBACK_SEARCH_CAPABILITIES,
      enabled: true,
      provider: "tracehound",
      display_name: "Enterprise Search",
      requires_user_token: false,
    },
    preferences: { ...DEFAULT_PREFERENCES },
    storageHealth: { ...DEFAULT_STORAGE_HEALTH },
    hasLlmToken: false,
    hasSearchToken: false,
    llmConnectionState: "unconfigured",
    llmConnectionError: null,
    models: [],
    selectedModelId: undefined,
    selectedModel: null,
    workspaceVersion: 0,
    lastSyncEvent: null,
    onboardingOpen: false,
    openOnboarding: vi.fn(),
    closeOnboarding: vi.fn(async () => {}),
    zipImportOpen: false,
    zipImportInitialFile: null,
    openZipImport: vi.fn(),
    closeZipImport: vi.fn(),
    refreshBootstrap: vi.fn(async () => {}),
    refreshModels: vi.fn(async () => ({
      ok: true,
      models: [],
      diagnostic: "ok",
    })),
    testLlmConnection: vi.fn(async () => ({
      ok: true,
      status: 200,
      models: [],
      recommendedModelId: "Qwen/Qwen2.5-72B-Instruct",
      diagnostic: "Connection verified — 2 models available.",
    })),
    saveLlmToken: vi.fn(async () => ({
      ok: true,
      status: 200,
      models: [],
      recommendedModelId: "Qwen/Qwen2.5-72B-Instruct",
      diagnostic: "Saved",
    })),
    saveSearchToken: vi.fn(async () => {}),
    clearAllCredentials: vi.fn(async () => {}),
    selectModel: vi.fn(async () => {}),
    markTokenExpired: vi.fn(),
    refreshStorageHealth: vi.fn(async () => DEFAULT_STORAGE_HEALTH),
    requestPersistentStorage: vi.fn(async () => true),
    sweepOrphanBlobs: vi.fn(async () => 0),
    markBackupCompleted: vi.fn(async () => {}),
    resetPythonRuntime: vi.fn(async () => {}),
    ...overrides,
  };
}

describe("SafeMarkdown", () => {
  it("renders raw HTML strictly as inert text and blocks unsafe link protocols", async () => {
    const md = [
      "# Security Check",
      "",
      "<script>window.pwned = true;</script><img src=x onerror=alert(1)>",
      "",
      "[Safe HTTPS](https://docs.corp.internal/runbook) | [Safe Mail](mailto:sre@corp.internal)",
      "[Blocked JS](javascript:alert(1)) | [Blocked Data](data:text/html,<svg/onload=alert(1)>)",
    ].join("\n");

    await render(<SafeMarkdown content={md} />);

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("<script>window.pwned = true;</script>");

    const links = Array.from(container.querySelectorAll("a"));
    expect(links.map((a) => a.getAttribute("href"))).toEqual([
      "https://docs.corp.internal/runbook",
      "mailto:sre@corp.internal",
    ]);
    expect(links[0].getAttribute("rel")).toBe("noreferrer noopener");
    expect(container.textContent).toContain("Blocked JS");
    expect(container.textContent).toContain("Blocked Data");
  });

  it("renders one-click Copy on fenced code blocks and clickable citations", async () => {
    const onCitationClick = vi.fn();
    const citations: Citation[] = [
      {
        id: "c1",
        kind: "artifact",
        provider: "local-artifact",
        externalDocId: "art-1",
        title: "incident.pdf",
        canonicalUrl: "",
        excerptSnapshot: "timeout on port 6333",
        pageNumber: 14,
      },
    ];
    const md = "Root cause documented in [1].\n\n```python\nprint('hello')\n```";

    await render(
      <SafeMarkdown content={md} citations={citations} onCitationClick={onCitationClick} />
    );

    const citeBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "1"
    );
    expect(citeBtn).toBeDefined();
    await act(async () => {
      citeBtn!.click();
    });
    expect(onCitationClick).toHaveBeenCalledWith(citations[0]);

    const copyBtn = container.querySelector('button[aria-label="Copy python block"]') as HTMLButtonElement;
    expect(copyBtn).not.toBeNull();
    await act(async () => {
      copyBtn.click();
    });
    expect(copyClipboardMock).toHaveBeenCalledWith("print('hello')");
  });
});

describe("SandboxedHtmlViewer", () => {
  it("defaults to Safe Preview sandbox='' and upgrades to sandbox='allow-scripts' on opt-in", async () => {
    const onSave = vi.fn(async () => {});
    await render(
      <SandboxedHtmlViewer
        markup="<h1>Chart</h1><script>console.log('hi')</script>"
        kind="html"
        title="report.html"
        onSave={onSave}
      />
    );

    let iframe = container.querySelector("iframe") as HTMLIFrameElement;
    expect(iframe).not.toBeNull();
    expect(iframe.getAttribute("sandbox")).toBe("");
    expect(container.querySelector('[role="alert"]')).toBeNull();

    // Opt into Interactive Preview
    const checkbox = container.querySelector('input[type="checkbox"]') as HTMLInputElement;
    await act(async () => {
      checkbox.click();
    });

    iframe = container.querySelector("iframe") as HTMLIFrameElement;
    expect(iframe.getAttribute("sandbox")).toBe("allow-scripts");
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("connect-src 'none'");

    // Switch to Split View and save edited source
    const splitBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Split View"
    );
    expect(splitBtn).toBeDefined();
    await act(async () => {
      splitBtn!.click();
    });

    const textarea = container.querySelector("textarea") as HTMLTextAreaElement;
    expect(textarea).not.toBeNull();
    await act(async () => {
      setNativeInputValue(textarea, "<h1>Updated Report</h1>");
    });

    const saveBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save v(n+1)")
    );
    expect(saveBtn).toBeDefined();
    await act(async () => {
      saveBtn!.click();
    });
    expect(onSave).toHaveBeenCalledWith("<h1>Updated Report</h1>", "Edited HTML artifact");
  });
});

describe("CsvTableViewer", () => {
  it("renders CSV rows with quoted commas and toggles Raw CSV mode", async () => {
    const csv = 'service,status,note\nqdrant,degraded,"timeout, retry 3x"\napi,healthy,"ok ""fine"""';
    await render(<CsvTableViewer text={csv} />);

    const headers = Array.from(container.querySelectorAll("thead th")).map((th) =>
      th.textContent?.trim()
    );
    expect(headers).toEqual(["service", "status", "note"]);

    const cells = Array.from(container.querySelectorAll("tbody td")).map((td) =>
      td.textContent?.trim()
    );
    expect(cells).toContain("timeout, retry 3x");
    expect(cells).toContain('ok "fine"');

    const rawToggle = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Raw CSV"
    );
    await act(async () => {
      rawToggle!.click();
    });
    expect(container.querySelector("table")).toBeNull();
    expect(container.textContent).toContain("timeout, retry 3x");
  });
});

describe("ArtifactDiffViewer", () => {
  it("shows added/removed line stats and switches between Unified and Side-by-Side", async () => {
    await render(
      <ArtifactDiffViewer
        oldLabel="v1"
        newLabel="v2"
        oldText={"line1\noldLine\nline3"}
        newText={"line1\nnewLineA\nnewLineB\nline3"}
      />
    );

    expect(container.textContent).toContain("v1 → v2");
    expect(container.textContent).toContain("+2");
    expect(container.textContent).toContain("-1");

    const splitBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Side-by-Side"
    );
    await act(async () => {
      splitBtn!.click();
    });
    expect(container.querySelector("table")).not.toBeNull();
    expect(container.textContent).toContain("newLineB");
  });
});

describe("ApprovalCard", () => {
  it("shows server, tool name, exact JSON args and fires approve/deny callbacks", async () => {
    const onDecide = vi.fn();
    const approval: PendingApproval = {
      id: "apr-1",
      toolCallId: "tc-1",
      serverId: "corp-jira",
      serverName: "Internal Jira",
      toolName: "create_issue",
      argumentsJson: '{"project":"SRE","summary":"Investigate latency"}',
      kind: "mcp",
      createdAt: "2026-12-06T01:00:00Z",
      tabSessionId: "tab-1",
      status: "pending",
    };

    await render(<ApprovalCard approval={approval} onDecide={onDecide} />);

    expect(container.textContent).toContain("Internal Jira");
    expect(container.textContent).toContain("create_issue");
    expect(container.textContent).toContain('"project": "SRE"');

    const approveBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Approve"
    );
    const denyBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Deny"
    );

    await act(async () => {
      approveBtn!.click();
      denyBtn!.click();
    });
    expect(onDecide).toHaveBeenNthCalledWith(1, approval, "approved");
    expect(onDecide).toHaveBeenNthCalledWith(2, approval, "denied");
  });

  it("renders cancelled_reload approvals gracefully without action buttons", async () => {
    const stale: PendingApproval = {
      id: "apr-2",
      toolCallId: "tc-2",
      toolName: "run_python",
      argumentsJson: '{"code":"print(1)"}',
      kind: "python",
      createdAt: "2026-12-06T01:00:00Z",
      tabSessionId: "old-tab",
      status: "cancelled_reload",
    };

    await render(<ApprovalCard approval={stale} onDecide={vi.fn()} />);

    expect(container.textContent).toContain("Cancelled (tab reloaded)");
    expect(container.querySelectorAll("button").length).toBe(0);
  });
});

describe("OnboardingModal", () => {
  it("hides search token input when requires_user_token is false and displays 401 diagnostic", async () => {
    const testLlmConnection = vi.fn(async () => ({
      ok: false,
      status: 401,
      models: [],
      diagnostic: "401 Unauthorized — Invalid or expired personal LLM API token.",
    }));
    const onClose = vi.fn();
    const ctx = createMockContext({ testLlmConnection });

    await render(
      <WorkbenchContext.Provider value={ctx}>
        <OnboardingModal open={true} onClose={onClose} />
      </WorkbenchContext.Provider>
    );

    // Search token input must NOT render when requires_user_token === false
    expect(container.querySelector("#onboarding-search-token")).toBeNull();
    // Configurable portal link should render
    const portalLink = container.querySelector(
      'a[href="https://llm-portal.corp.internal/tokens"]'
    );
    expect(portalLink).not.toBeNull();

    const tokenInput = container.querySelector("#onboarding-llm-token") as HTMLInputElement;
    await act(async () => {
      setNativeInputValue(tokenInput, "sk-bad-token");
    });

    const testBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Test Connection"
    );
    await act(async () => {
      testBtn!.click();
    });

    expect(testLlmConnection).toHaveBeenCalledWith("sk-bad-token");
    expect(container.textContent).toContain("401 Unauthorized");

    // Dismissing to use Search immediately without LLM token works
    const dismissBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Use Search without LLM token")
    );
    expect(dismissBtn).toBeDefined();
    await act(async () => {
      dismissBtn!.click();
    });
    expect(onClose).toHaveBeenCalledWith(true);
  });

  it("renders search token input when requires_user_token is true and auto-selects recommended model", async () => {
    const selectModel = vi.fn(async () => {});
    const testLlmConnection = vi.fn(async () => ({
      ok: true,
      status: 200,
      models: [],
      recommendedModelId: "Qwen/Qwen2.5-72B-Instruct",
      diagnostic: "Connection verified — 1 model available.",
    }));
    const ctx = createMockContext({
      searchCapabilities: {
        ...FALLBACK_SEARCH_CAPABILITIES,
        enabled: true,
        requires_user_token: true,
      },
      testLlmConnection,
      selectModel,
    });

    await render(
      <WorkbenchContext.Provider value={ctx}>
        <OnboardingModal open={true} onClose={vi.fn()} />
      </WorkbenchContext.Provider>
    );

    expect(container.querySelector("#onboarding-search-token")).not.toBeNull();

    // Switch persistence to device to reveal TTL days input
    const deviceRadio = container.querySelector(
      'input[name="token-persistence"][value="device"]'
    ) as HTMLInputElement;
    await act(async () => {
      deviceRadio.click();
    });
    expect(container.querySelector("#onboarding-ttl-days")).not.toBeNull();

    const tokenInput = container.querySelector("#onboarding-llm-token") as HTMLInputElement;
    await act(async () => {
      setNativeInputValue(tokenInput, "sk-valid-token");
    });

    const testBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Test Connection"
    );
    await act(async () => {
      testBtn!.click();
    });

    expect(selectModel).toHaveBeenCalledWith("Qwen/Qwen2.5-72B-Instruct");
    expect(container.textContent).toContain("Connection verified");
  });
});

describe("LogSnippetViewer & Utility Helpers", () => {
  it("highlights exact cited line range in LogSnippetViewer", async () => {
    await render(
      <LogSnippetViewer
        text={"line 1\nERR timeout\nstack trace\nline 4"}
        label="LOG"
        highlightLineStart={2}
        highlightLineEnd={3}
      />
    );

    const highlighted = container.querySelectorAll('[data-highlighted="true"]');
    expect(highlighted.length).toBe(2);
    expect(highlighted[0].getAttribute("data-line-number")).toBe("2");
    expect(highlighted[1].getAttribute("data-line-number")).toBe("3");
  });

  it("enriches discovered LLM models with catalog overrides and conservative defaults", () => {
    const catalog = {
      ...FALLBACK_CATALOG,
      models: {
        default_capabilities: {
          context_window: 32768,
          default_max_tokens: 4096,
          supports_vision: false,
          supports_tools: false,
          supports_reasoning: false,
        },
        overrides: [
          {
            id: "Qwen/Qwen2.5-72B-Instruct",
            display_name: "Qwen 2.5 72B",
            context_window: 65536,
            default_max_tokens: 4096,
            supports_vision: false,
            supports_tools: true,
            supports_reasoning: false,
            recommended: true,
          },
        ],
      },
    };

    const merged = mergeDiscoveredModels(
      [{ id: "unknown-vllm-model" }, { id: "Qwen/Qwen2.5-72B-Instruct" }],
      catalog
    );
    expect(merged[0].id).toBe("Qwen/Qwen2.5-72B-Instruct");
    expect(merged[0].supportsTools).toBe(true);
    expect(merged[0].contextWindow).toBe(65536);
    expect(merged[1].id).toBe("unknown-vllm-model");
    expect(merged[1].supportsTools).toBe(false);
    expect(merged[1].contextWindow).toBe(32768);
  });

  it("formats bytes, token counts, and diffs accurately", () => {
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatTokenCount(65536)).toBe("66k");
    expect(formatTokenCount(4200)).toBe("4.2k");
    const diff = computeLineDiff("a\nb", "a\nc");
    expect(diff.some((d) => d.type === "removed" && d.text === "b")).toBe(true);
    expect(diff.some((d) => d.type === "added" && d.text === "c")).toBe(true);
  });
});

describe("AppShell & Search Disabled State", () => {
  it("hides Search nav link when searchCapabilities.enabled is false and shows storage/private banners", async () => {
    const ctx = createMockContext({
      searchCapabilities: { ...FALLBACK_SEARCH_CAPABILITIES, enabled: false, provider: "none" },
      storageHealth: {
        persisted: false,
        usageBytes: 750 * 1024 * 1024,
        quotaBytes: 1000 * 1024 * 1024,
        percentUsed: 75,
        warningAt70Pct: true,
        isLikelyPrivateMode: true,
        storageBackend: "opfs",
      },
    });

    await render(
      <MemoryRouter initialEntries={["/search"]}>
        <WorkbenchContext.Provider value={ctx}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/search" element={<SearchPage />} />
            </Route>
          </Routes>
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    const navLinks = Array.from(container.querySelectorAll("nav a")).map((a) =>
      a.textContent?.trim()
    );
    expect(navLinks).not.toContain("Search");
    expect(navLinks).toContain("Rooms");
    expect(navLinks).toContain("Skills & MCP");
    expect(navLinks).toContain("Settings & Backup");

    expect(container.textContent).toContain("Private / Incognito browsing detected");
    expect(container.textContent).toContain("Local browser storage is 75% full");
    expect(container.textContent).toContain("Enterprise Search Disabled");
  });
});

describe("ZipImportModal", () => {
  it("requires explicit opt-in checkboxes before enabling imported Skills and Custom MCP servers", async () => {
    inspectZipMock.mockResolvedValue({
      scope: "room",
      schemaVersion: 1,
      roomCount: 1,
      roomNames: ["Incident RCA"],
      chatCount: 2,
      artifactCount: 3,
      pinnedDocCount: 1,
      skills: [{ slug: "sre-rca", name: "SRE RCA", description: "Postmortem playbook" }],
      customMcpServers: [{ id: "m1", name: "Internal Alerts", url: "https://alerts.corp.internal/mcp" }],
      totalUncompressedBytes: 20480,
      warnings: ["Stripped deprecated field"],
    });
    importZipMock.mockResolvedValue({
      importedRoomIds: ["room-1"],
      importedSkillCount: 1,
      importedMcpCount: 0,
    });

    const ctx = createMockContext();
    const fakeZip = new File(["PK"], "incident.zip", { type: "application/zip" });

    await render(
      <MemoryRouter>
        <WorkbenchContext.Provider value={ctx}>
          <ZipImportModal open={true} initialFile={fakeZip} onClose={vi.fn()} />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    expect(container.textContent).toContain("Incident RCA");
    expect(container.textContent).toContain("sre-rca");
    expect(container.textContent).toContain("https://alerts.corp.internal/mcp");

    const checkboxes = Array.from(
      container.querySelectorAll('input[type="checkbox"]')
    ) as HTMLInputElement[];
    expect(checkboxes.length).toBe(2);
    // Both must default to UNCHECKED (safe by default)
    expect(checkboxes[0].checked).toBe(false);
    expect(checkboxes[1].checked).toBe(false);

    // Opt-in only to skills, leave custom MCP disabled
    await act(async () => {
      checkboxes[0].click();
    });

    const confirmBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Confirm Import"
    );
    await act(async () => {
      confirmBtn!.click();
    });

    expect(importZipMock).toHaveBeenCalledWith(ctx.repo, ctx.searchManager, fakeZip, {
      enableImportedSkills: true,
      enableImportedMcpServers: false,
    });
    expect(container.textContent).toContain("Import Completed Successfully");
  });
});
