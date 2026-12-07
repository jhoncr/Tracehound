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
const runAgentTurnMock = vi.fn();
vi.mock("../agent/agentLoop", () => ({
  runAgentTurn: (...args: unknown[]) => runAgentTurnMock(...args),
  reconcileStaleApprovals: vi.fn(async () => 0),
}));

const ingestUploadedFileMock = vi.fn();
vi.mock("../storage/mediaPipeline", () => ({
  MEDIA_LIMITS: {
    TEXT_MAX_BYTES: 10 * 1024 * 1024,
    HTML_MAX_BYTES: 10 * 1024 * 1024,
    PDF_MAX_BYTES: 50 * 1024 * 1024,
    PDF_MAX_PAGES: 500,
    IMAGE_MAX_BYTES: 15 * 1024 * 1024,
    SCANNED_PDF_AVG_CHARS: 20,
  },
  detectArtifactKind: vi.fn(() => "image"),
  ingestUploadedFile: (...args: unknown[]) => ingestUploadedFileMock(...args),
}));

const inspectZipMock = vi.fn();
const importZipMock = vi.fn();
const exportSkillBundleZipMock = vi.fn();
const importSkillBundleMock = vi.fn();
vi.mock("../storage/zipArchive", () => ({
  SKILL_FILE_LIMITS: { MAX_FILE_BYTES: 1024 * 1024, MAX_BUNDLE_BYTES: 5 * 1024 * 1024 },
  exportRoomZip: vi.fn(),
  exportWorkspaceZip: vi.fn(),
  exportSkillBundleZip: (...args: unknown[]) => exportSkillBundleZipMock(...args),
  importSkillBundle: (...args: unknown[]) => importSkillBundleMock(...args),
  inspectZipArchive: (...args: unknown[]) => inspectZipMock(...args),
  importZipArchive: (...args: unknown[]) => importZipMock(...args),
}));

import { AppShell } from "../components/AppShell";
import { ApprovalCard } from "../components/ApprovalCard";
import { ChatPane } from "../components/ChatPane";
import { CommandPalette } from "../components/CommandPalette";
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
  WorkbenchProvider,
  buildCatalogFallbackModels,
  mergeDiscoveredModels,
  useWorkbench,
  type WorkbenchContextValue,
} from "../context/WorkbenchContext";
import { createDeviceLocalStore } from "../storage/deviceLocalStore";
import { createWorkspaceRepository } from "../storage/indexedDbOpfsAdapter";
import { GatewayClient } from "../api/gatewayClient";
import { RoomWorkspacePage } from "../pages/RoomWorkspacePage";
import { SearchPage } from "../pages/SearchPage";
import { SkillsMcpPage } from "../pages/SkillsMcpPage";
import type { Artifact, Chat, Citation, Message, PendingApproval, Room } from "../types/contracts";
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
  runAgentTurnMock.mockReset();
  ingestUploadedFileMock.mockReset();
  exportSkillBundleZipMock.mockReset();
  importSkillBundleMock.mockReset();
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = vi.fn();
  }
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
    commandPaletteOpen: false,
    setCommandPaletteOpen: vi.fn(),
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

  it("highlights bundled scripts/ with amber security warning distinguishing pure-Python vs shell scripts", async () => {
    inspectZipMock.mockResolvedValue({
      scope: "skill",
      schemaVersion: 1,
      roomCount: 0,
      roomNames: [],
      chatCount: 0,
      artifactCount: 0,
      pinnedDocCount: 0,
      skills: [
        {
          slug: "ops-triage",
          name: "Ops Triage",
          description: "Automated triage bundle",
          fileCount: 3,
          bundledScripts: [
            { relativePath: "scripts/parse_metrics.py", executableInPyodide: true },
            { relativePath: "scripts/kubectl_dump.sh", executableInPyodide: false },
          ],
        },
      ],
      customMcpServers: [],
      totalUncompressedBytes: 4096,
      warnings: ["Skill 'ops-triage' contains bundled scripts/."],
    });

    const ctx = createMockContext();
    const fakeZip = new File(["PK"], "ops-triage.zip", { type: "application/zip" });

    await render(
      <MemoryRouter>
        <WorkbenchContext.Provider value={ctx}>
          <ZipImportModal open={true} initialFile={fakeZip} onClose={vi.fn()} />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    expect(container.textContent).toContain("Skill Bundle Archive");
    const badge = container.querySelector('[data-testid="zip-bundled-scripts-badge"]');
    const warning = container.querySelector('[data-testid="zip-bundled-scripts-warning"]');
    expect(badge).not.toBeNull();
    expect(badge?.textContent).toContain("Bundled scripts/ detected (2)");
    expect(warning).not.toBeNull();
    expect(container.textContent).toContain("scripts/parse_metrics.py");
    expect(container.textContent).toContain("Pure-Python (.py)");
    expect(container.textContent).toContain("scripts/kubectl_dump.sh");
    expect(container.textContent).toContain("Unsupported shell/binary script");

    const checkbox = container.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(checkbox).not.toBeNull();
    expect(checkbox.checked).toBe(false);
  });
});

describe("supportsStreamUsage propagation", () => {
  it("propagates supports_stream_usage defaults and model overrides onto DiscoveredModel", () => {
    const catalog = {
      ...FALLBACK_CATALOG,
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
            id: "vllm-stream-usage",
            display_name: "vLLM Stream Usage",
            context_window: 65536,
            default_max_tokens: 4096,
            supports_vision: false,
            supports_tools: true,
            supports_reasoning: true,
            supports_stream_usage: true,
            recommended: true,
          },
        ],
      },
    };

    const merged = mergeDiscoveredModels(
      [{ id: "vllm-stream-usage" }, { id: "legacy-vllm" }],
      catalog
    );
    expect(merged[0].supportsStreamUsage).toBe(true);
    expect(merged[1].supportsStreamUsage).toBe(false);

    const fallback = buildCatalogFallbackModels(catalog);
    expect(fallback[0].supportsStreamUsage).toBe(true);
  });
});

describe("CommandPalette & Global Cmd/Ctrl+K Trigger", () => {
  it("filters rooms, chats, artifacts, and skills and navigates with keyboard arrows & Enter", async () => {
    const mockRooms: Room[] = [
      {
        id: "room-1",
        name: "Qdrant Timeout RCA",
        description: "Investigate vector search latency",
        systemInstructions: "",
        defaultSearchScope: [],
        enabledSkillIds: [],
        enabledMcpIds: [],
        autoRunPython: false,
        createdAt: "2026-12-06T00:00:00Z",
        updatedAt: "2026-12-07T00:00:00Z",
      },
    ];
    const mockChats: Chat[] = [
      {
        id: "chat-1",
        roomId: "room-1",
        title: "Pool tuning analysis",
        attachedArtifactIds: [],
        createdAt: "2026-12-06T00:00:00Z",
        updatedAt: "2026-12-07T00:00:00Z",
      },
    ];
    const mockArtifacts: Artifact[] = [
      {
        id: "art-1",
        roomId: "room-1",
        name: "timeout-trace.log",
        mimeType: "text/plain",
        kind: "log",
        currentVersion: 1,
        sha256: "abc",
        sizeBytes: 512,
        createdBy: "user",
        createdAt: "2026-12-06T00:00:00Z",
        updatedAt: "2026-12-07T00:00:00Z",
      },
    ];

    const onClose = vi.fn();
    const ctx = createMockContext({
      repo: {
        listRooms: vi.fn(async () => mockRooms),
        listChats: vi.fn(async () => mockChats),
        listArtifacts: vi.fn(async () => mockArtifacts),
        listPersonalSkills: vi.fn(async () => [
          {
            id: "ps-1",
            slug: "csv-profiler",
            name: "CSV Profiler",
            description: "Analyze CSV anomalies",
            bodyMarkdown: "# CSV",
            updatedAt: "2026-12-07T00:00:00Z",
          },
        ]),
      } as unknown as WorkbenchContextValue["repo"],
      catalog: {
        ...FALLBACK_CATALOG,
        skills: [
          {
            slug: "sre-postmortem",
            name: "SRE Postmortem",
            description: "Root cause template",
            tags: ["sre"],
            body_markdown: "# SRE",
          },
        ],
      },
    });

    await render(
      <MemoryRouter initialEntries={["/rooms"]}>
        <WorkbenchContext.Provider value={ctx}>
          <CommandPalette open={true} onClose={onClose} />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    expect(container.textContent).toContain("Qdrant Timeout RCA");
    expect(container.textContent).toContain("timeout-trace.log");
    expect(container.textContent).toContain("/sre-postmortem");
    expect(container.textContent).toContain("/csv-profiler");

    const input = container.querySelector('input[role="combobox"]') as HTMLInputElement;
    expect(input).not.toBeNull();

    // Filter to artifact
    await act(async () => {
      setNativeInputValue(input, "timeout-trace");
    });
    const options = Array.from(container.querySelectorAll('[role="option"]'));
    expect(options.length).toBeGreaterThanOrEqual(2); // artifact + quick enterprise search
    expect(options[0].textContent).toContain("timeout-trace.log");
    expect(options[1].textContent).toContain("Search Enterprise Search");

    // ArrowDown highlights Enterprise Search option; Escape closes palette
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
    });
    expect(container.querySelectorAll('[role="option"]')[1].getAttribute("aria-selected")).toBe("true");

    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("opens CommandPalette from AppShell header button", async () => {
    const setCommandPaletteOpen = vi.fn();
    const ctx = createMockContext({ setCommandPaletteOpen });

    await render(
      <MemoryRouter initialEntries={["/rooms"]}>
        <WorkbenchContext.Provider value={ctx}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/rooms" element={<div>Rooms Body</div>} />
            </Route>
          </Routes>
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    const btn = container.querySelector('button[aria-label="Open command palette"]') as HTMLButtonElement;
    expect(btn).not.toBeNull();
    expect(btn.textContent).toContain("⌘K");
    await act(async () => {
      btn.click();
    });
    expect(setCommandPaletteOpen).toHaveBeenCalledWith(true);
  });

  it("toggles commandPaletteOpen via global Cmd/Ctrl+K keyboard shortcut in WorkbenchProvider", async () => {
    vi.mocked(createDeviceLocalStore).mockReturnValue({
      getClientId: vi.fn(async () => "cid-1"),
      getTabSessionId: vi.fn(() => "tab-1"),
      getPreferences: vi.fn(async () => ({ ...DEFAULT_PREFERENCES })),
      updatePreferences: vi.fn(async () => ({ ...DEFAULT_PREFERENCES })),
      getToken: vi.fn(async () => null),
      setToken: vi.fn(async () => {}),
      deleteToken: vi.fn(async () => {}),
      clearAllCredentials: vi.fn(async () => {}),
      subscribeCredentialChanges: vi.fn(() => () => {}),
      getRoomSearchIndex: vi.fn(async () => null),
      setRoomSearchIndex: vi.fn(async () => {}),
      deleteRoomSearchIndex: vi.fn(async () => {}),
    });
    vi.mocked(createWorkspaceRepository).mockReturnValue({
      listRooms: vi.fn(async () => []),
      getStorageHealth: vi.fn(async () => ({ ...DEFAULT_STORAGE_HEALTH })),
      sweepOrphanBlobs: vi.fn(async () => 0),
      subscribeChanges: vi.fn(() => () => {}),
    } as unknown as WorkbenchContextValue["repo"]);
    vi.mocked(GatewayClient).mockImplementation(
      () =>
        ({
          getCatalog: vi.fn(async () => FALLBACK_CATALOG),
          getSearchCapabilities: vi.fn(async () => FALLBACK_SEARCH_CAPABILITIES),
        }) as unknown as GatewayClient
    );

    function PaletteProbe() {
      const { commandPaletteOpen } = useWorkbench();
      return <div data-testid="palette-state">{commandPaletteOpen ? "OPEN" : "CLOSED"}</div>;
    }

    await render(
      <WorkbenchProvider>
        <PaletteProbe />
      </WorkbenchProvider>
    );

    expect(container.querySelector('[data-testid="palette-state"]')?.textContent).toBe("CLOSED");

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true }));
    });
    expect(container.querySelector('[data-testid="palette-state"]')?.textContent).toBe("OPEN");

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", metaKey: true, bubbles: true }));
    });
    expect(container.querySelector('[data-testid="palette-state"]')?.textContent).toBe("CLOSED");
  });
});

describe("ChatPane Power-User UX, /skill-name Autocomplete, Error Banners, Edit & Fork", () => {
  const sampleRoom: Room = {
    id: "room-1",
    name: "SRE Room",
    description: "",
    systemInstructions: "",
    defaultSearchScope: [],
    enabledSkillIds: [],
    enabledMcpIds: [],
    autoRunPython: false,
    createdAt: "2026-12-07T00:00:00Z",
    updatedAt: "2026-12-07T00:00:00Z",
  };

  const sampleChat: Chat = {
    id: "chat-1",
    roomId: "room-1",
    title: "Latency Chat",
    attachedArtifactIds: ["art-1"],
    createdAt: "2026-12-07T00:00:00Z",
    updatedAt: "2026-12-07T00:00:00Z",
  };

  const sampleMessages: Message[] = [
    {
      id: "msg-1",
      chatId: "chat-1",
      seq: 1,
      role: "user",
      content: "Why did latency spike?",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
      createdAt: "2026-12-07T00:01:00Z",
    },
    {
      id: "msg-2",
      chatId: "chat-1",
      seq: 2,
      role: "assistant",
      content: "Connection pool exhausted on port 6333.",
      reasoningContent: "Examined logs and identified pool exhaustion.",
      model: "Qwen/Qwen2.5-72B-Instruct",
      citations: [],
      toolCalls: [],
      attachedArtifactIds: [],
      producedArtifactIds: [],
      createdAt: "2026-12-07T00:01:05Z",
    },
  ];

  const sampleArtifact: Artifact = {
    id: "art-1",
    roomId: "room-1",
    name: "service.log",
    mimeType: "text/plain",
    kind: "log",
    currentVersion: 1,
    sha256: "abc",
    sizeBytes: 256,
    createdBy: "user",
    createdAt: "2026-12-07T00:00:00Z",
    updatedAt: "2026-12-07T00:00:00Z",
  };

  it("filters and inserts /skill-name via composer autocomplete and renders Thinking panel", async () => {
    const ctx = createMockContext({
      hasLlmToken: true,
      repo: {
        listMessages: vi.fn(async () => sampleMessages),
        listPersonalSkills: vi.fn(async () => [
          {
            id: "ps-1",
            slug: "log-triage",
            name: "Log Triage",
            description: "Quick stack trace analyzer",
            bodyMarkdown: "# Log Triage",
            updatedAt: "2026-12-07T00:00:00Z",
          },
        ]),
      } as unknown as WorkbenchContextValue["repo"],
      catalog: {
        ...FALLBACK_CATALOG,
        skills: [
          {
            slug: "sre-postmortem",
            name: "SRE Postmortem",
            description: "Root cause template",
            tags: [],
            body_markdown: "# SRE",
          },
        ],
      },
    });

    await render(
      <MemoryRouter>
        <WorkbenchContext.Provider value={ctx}>
          <ChatPane
            room={sampleRoom}
            chat={sampleChat}
            artifacts={[sampleArtifact]}
            pins={[]}
            attachedArtifactIds={[]}
            onToggleAttachArtifact={vi.fn()}
            onClearAttachments={vi.fn()}
            onCreateFirstChat={vi.fn(async () => sampleChat)}
            onRoomUpdated={vi.fn()}
            onCitationClick={vi.fn()}
            onArtifactProduced={vi.fn()}
            onOpenArtifactById={vi.fn()}
          />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    // Collapsible Thinking panel shows reasoningContent
    const thinking = container.querySelector('[data-testid="thinking-panel"]');
    expect(thinking).not.toBeNull();
    expect(thinking?.textContent).toContain("Thinking");
    expect(thinking?.textContent).toContain("Examined logs and identified pool exhaustion.");

    // Type /sre in composer -> autocomplete dropdown opens and Enter inserts /sre-postmortem
    const textarea = container.querySelector("textarea") as HTMLTextAreaElement;
    await act(async () => {
      setNativeInputValue(textarea, "/sre");
    });

    const listbox = container.querySelector('[aria-label="Skill slash autocomplete"]');
    expect(listbox).not.toBeNull();
    expect(listbox?.textContent).toContain("/sre-postmortem");

    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(textarea.value).toBe("/sre-postmortem ");
    expect(runAgentTurnMock).not.toHaveBeenCalled();
  });

  it("displays actionable 429 rate-limited countdown banner and 400 context-length recovery banner", async () => {
    const onClearAttachments = vi.fn();
    const onNewChat = vi.fn();

    const ctx = createMockContext({
      hasLlmToken: true,
      repo: {
        listMessages: vi.fn(async () => sampleMessages),
        listPersonalSkills: vi.fn(async () => []),
      } as unknown as WorkbenchContextValue["repo"],
    });

    await render(
      <MemoryRouter>
        <WorkbenchContext.Provider value={ctx}>
          <ChatPane
            room={sampleRoom}
            chat={sampleChat}
            artifacts={[sampleArtifact]}
            pins={[]}
            attachedArtifactIds={["art-1"]}
            onToggleAttachArtifact={vi.fn()}
            onClearAttachments={onClearAttachments}
            onCreateFirstChat={vi.fn(async () => sampleChat)}
            onNewChat={onNewChat}
            onRoomUpdated={vi.fn()}
            onCitationClick={vi.fn()}
            onArtifactProduced={vi.fn()}
            onOpenArtifactById={vi.fn()}
          />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    // 1. Trigger 429 rate_limited result
    runAgentTurnMock.mockResolvedValueOnce({
      assistantMessage: sampleMessages[1],
      pausedReason: "error",
      errorKind: "rate_limited",
      retryAfterSeconds: 18,
      errorMessage: "Too many requests",
      budget: { usedTokens: 1000, maxTokens: 32000, percent: 3, prunedToolOutputs: 0, droppedMessages: 0 },
    });

    const textarea = container.querySelector("textarea") as HTMLTextAreaElement;
    await act(async () => {
      setNativeInputValue(textarea, "Check metrics");
    });
    const sendBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Send"
    );
    await act(async () => {
      sendBtn!.click();
    });

    const rateBanner = container.querySelector('[data-error-kind="rate_limited"]');
    expect(rateBanner).not.toBeNull();
    expect(rateBanner?.textContent).toContain("Rate limited — retry in 18s");

    // 2. Trigger 400 context_length result
    runAgentTurnMock.mockResolvedValueOnce({
      assistantMessage: sampleMessages[1],
      pausedReason: "error",
      errorKind: "context_length",
      errorMessage: "maximum context length exceeded",
      budget: { usedTokens: 32000, maxTokens: 32000, percent: 100, prunedToolOutputs: 0, droppedMessages: 0 },
    });

    await act(async () => {
      setNativeInputValue(textarea, "Analyze entire huge dump");
    });
    const sendBtn2 = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Send"
    );
    await act(async () => {
      sendBtn2!.click();
    });

    const ctxBanner = container.querySelector('[data-error-kind="context_length"]');
    expect(ctxBanner).not.toBeNull();
    expect(ctxBanner?.textContent).toContain(
      "Context window exceeded — trim older turns or detach an artifact"
    );

    const detachBtn = Array.from(ctxBanner!.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Detach Artifacts")
    );
    const freshBtn = Array.from(ctxBanner!.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Start Fresh Chat")
    );
    expect(detachBtn).toBeDefined();
    expect(freshBtn).toBeDefined();

    await act(async () => {
      detachBtn!.click();
      freshBtn!.click();
    });
    expect(onClearAttachments).toHaveBeenCalledTimes(1);
    expect(onNewChat).toHaveBeenCalledTimes(1);
  });

  it("supports Edit & Regenerate (truncate + update + skipAppendUserMessage) and Fork Chat From Here", async () => {
    const truncateMock = vi.fn(async () => 1);
    const updateMessageMock = vi.fn(async () => ({ ...sampleMessages[0], content: "Edited prompt" }));
    const forkedChat: Chat = { ...sampleChat, id: "chat-forked", title: "Latency Chat (Fork)" };
    const forkChatMock = vi.fn(async () => forkedChat);
    const onChatForked = vi.fn();

    runAgentTurnMock.mockResolvedValue({
      assistantMessage: sampleMessages[1],
      budget: { usedTokens: 500, maxTokens: 32000, percent: 2, prunedToolOutputs: 0, droppedMessages: 0 },
    });

    const ctx = createMockContext({
      hasLlmToken: true,
      repo: {
        listMessages: vi.fn(async () => sampleMessages),
        listPersonalSkills: vi.fn(async () => []),
        truncateChatMessagesAfter: truncateMock,
        updateMessage: updateMessageMock,
        forkChat: forkChatMock,
      } as unknown as WorkbenchContextValue["repo"],
    });

    await render(
      <MemoryRouter>
        <WorkbenchContext.Provider value={ctx}>
          <ChatPane
            room={sampleRoom}
            chat={sampleChat}
            artifacts={[sampleArtifact]}
            pins={[]}
            attachedArtifactIds={[]}
            onToggleAttachArtifact={vi.fn()}
            onClearAttachments={vi.fn()}
            onCreateFirstChat={vi.fn(async () => sampleChat)}
            onChatForked={onChatForked}
            onRoomUpdated={vi.fn()}
            onCitationClick={vi.fn()}
            onArtifactProduced={vi.fn()}
            onOpenArtifactById={vi.fn()}
          />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    // 1. Fork Chat From Here on assistant message (seq 2)
    const forkBtns = Array.from(container.querySelectorAll('button[aria-label="Fork chat from here"]'));
    expect(forkBtns.length).toBe(2);
    await act(async () => {
      (forkBtns[1] as HTMLButtonElement).click();
    });
    expect(forkChatMock).toHaveBeenCalledWith("chat-1", 2);
    expect(onChatForked).toHaveBeenCalledWith(forkedChat);

    // 2. Edit & Regenerate on user message (seq 1)
    const editBtn = container.querySelector('button[aria-label="Edit message"]') as HTMLButtonElement;
    expect(editBtn).not.toBeNull();
    await act(async () => {
      editBtn.click();
    });

    const editTextarea = container.querySelector(
      'textarea[aria-label="Edit user message"]'
    ) as HTMLTextAreaElement;
    expect(editTextarea).not.toBeNull();
    await act(async () => {
      setNativeInputValue(editTextarea, "Edited prompt about Qdrant");
    });

    const saveRegenBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save & Regenerate")
    );
    expect(saveRegenBtn).toBeDefined();
    await act(async () => {
      saveRegenBtn!.click();
    });

    expect(truncateMock).toHaveBeenCalledWith("chat-1", 1);
    expect(updateMessageMock).toHaveBeenCalledWith("msg-1", {
      content: "Edited prompt about Qdrant",
    });
    expect(runAgentTurnMock).toHaveBeenCalledWith(
      expect.objectContaining({
        userPrompt: "Edited prompt about Qdrant",
        skipAppendUserMessage: true,
      })
    );
  });

  it("ingests clipboard pasted images as pasted-screenshot-<timestamp>.png and auto-attaches", async () => {
    const onAttachArtifact = vi.fn();
    const onArtifactsChanged = vi.fn();
    ingestUploadedFileMock.mockResolvedValue({
      ...sampleArtifact,
      id: "art-img-1",
      name: "pasted-screenshot-12345.png",
      kind: "image",
      mimeType: "image/png",
    });

    const ctx = createMockContext({
      hasLlmToken: true,
      repo: {
        listMessages: vi.fn(async () => []),
        listPersonalSkills: vi.fn(async () => []),
      } as unknown as WorkbenchContextValue["repo"],
    });

    await render(
      <MemoryRouter>
        <WorkbenchContext.Provider value={ctx}>
          <ChatPane
            room={sampleRoom}
            chat={sampleChat}
            artifacts={[]}
            pins={[]}
            attachedArtifactIds={[]}
            onToggleAttachArtifact={vi.fn()}
            onAttachArtifact={onAttachArtifact}
            onArtifactsChanged={onArtifactsChanged}
            onClearAttachments={vi.fn()}
            onCreateFirstChat={vi.fn(async () => sampleChat)}
            onRoomUpdated={vi.fn()}
            onCitationClick={vi.fn()}
            onArtifactProduced={vi.fn()}
            onOpenArtifactById={vi.fn()}
          />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    const textarea = container.querySelector("textarea") as HTMLTextAreaElement;
    const pngBlob = new Blob(["fake-png"], { type: "image/png" });
    const pasteEvent = new Event("paste", { bubbles: true, cancelable: true }) as Event & {
      clipboardData: unknown;
    };
    Object.defineProperty(pasteEvent, "clipboardData", {
      value: {
        items: [
          {
            kind: "file",
            type: "image/png",
            getAsFile: () => pngBlob,
          },
        ],
        files: [],
      },
    });

    await act(async () => {
      textarea.dispatchEvent(pasteEvent);
    });

    expect(ingestUploadedFileMock).toHaveBeenCalledTimes(1);
    const callOpts = ingestUploadedFileMock.mock.calls[0][2] as { roomId: string; file: File };
    expect(callOpts.roomId).toBe("room-1");
    expect(callOpts.file.name).toMatch(/^pasted-screenshot-\d+\.png$/);
    expect(onAttachArtifact).toHaveBeenCalledWith("art-img-1");
    expect(onArtifactsChanged).toHaveBeenCalledTimes(1);
  });
});

describe("SkillsMcpPage Org Lazy Fetch & Personal Skill Bundles", () => {
  it("lazily fetches Org SKILL.md, badges unsupported shell scripts, and manages personal skill bundles", async () => {
    const getCatalogSkillFile = vi.fn(async (_slug: string, relPath: string) => ({
      text:
        relPath === "SKILL.md"
          ? "---\nname: SRE Postmortem\nslug: sre-postmortem\ndescription: Postmortem\n---\n\n# Lazy Loaded Body"
          : "# Reference Checklist",
      contentType: "text/markdown",
      bytes: new Uint8Array(),
    }));
    const listPersonalSkillFiles = vi.fn(async () => [
      {
        id: "psf-1",
        skillId: "ps-1",
        relativePath: "scripts/helper.py",
        mimeType: "text/x-python",
        sha256: "aaa",
        sizeBytes: 120,
        executableInPyodide: true,
        updatedAt: "2026-12-07T00:00:00Z",
      },
      {
        id: "psf-2",
        skillId: "ps-1",
        relativePath: "scripts/deploy.sh",
        mimeType: "application/x-sh",
        sha256: "bbb",
        sizeBytes: 90,
        executableInPyodide: false,
        updatedAt: "2026-12-07T00:00:00Z",
      },
    ]);
    const savePersonalSkillFile = vi.fn(async () => ({
      id: "psf-3",
      skillId: "ps-1",
      relativePath: "references/guide.md",
      mimeType: "text/markdown",
      sha256: "ccc",
      sizeBytes: 32,
      executableInPyodide: false,
      updatedAt: "2026-12-07T00:00:00Z",
    }));

    const ctx = createMockContext({
      gateway: { getCatalogSkillFile } as unknown as WorkbenchContextValue["gateway"],
      repo: {
        listPersonalSkills: vi.fn(async () => [
          {
            id: "ps-1",
            slug: "my-ops",
            name: "My Ops Skill",
            description: "Personal ops playbook",
            bodyMarkdown: "---\nname: My Ops Skill\nslug: my-ops\ndescription: Personal ops\n---\n# Ops",
            updatedAt: "2026-12-07T00:00:00Z",
          },
        ]),
        listPersonalMcpServers: vi.fn(async () => []),
        listPersonalSkillFiles,
        savePersonalSkillFile,
        deletePersonalSkillFile: vi.fn(async () => {}),
      } as unknown as WorkbenchContextValue["repo"],
      deviceStore: {
        getToken: vi.fn(async () => null),
      } as unknown as WorkbenchContextValue["deviceStore"],
      catalog: {
        ...FALLBACK_CATALOG,
        skills: [
          {
            slug: "sre-postmortem",
            name: "SRE Postmortem",
            description: "Structured RCA",
            tags: ["sre"],
            body_markdown: "",
            files: [
              {
                relative_path: "references/checklist.md",
                size_bytes: 200,
                mime_type: "text/markdown",
                executable_in_pyodide: false,
              },
              {
                relative_path: "scripts/kubectl.sh",
                size_bytes: 150,
                mime_type: "application/x-sh",
                executable_in_pyodide: false,
              },
            ],
          },
        ],
      },
    });

    await render(
      <MemoryRouter initialEntries={["/skills-mcp"]}>
        <WorkbenchContext.Provider value={ctx}>
          <SkillsMcpPage />
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    expect(getCatalogSkillFile).toHaveBeenCalledWith(
      "sre-postmortem",
      "SKILL.md",
      expect.any(AbortSignal)
    );
    expect(container.textContent).toContain("Lazy Loaded Body");
    expect(container.textContent).toContain("scripts/kubectl.sh");
    expect(container.textContent).toContain(
      "Not executable in v1 Pyodide — wrap behind an approved MCP server (v1) or enable K8sSandboxExecutor (Phase 4)"
    );

    // Switch to Personal Skill and verify bundled files manager + Import/Export buttons
    const personalBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("my-ops")
    );
    expect(personalBtn).toBeDefined();
    await act(async () => {
      personalBtn!.click();
    });

    expect(listPersonalSkillFiles).toHaveBeenCalledWith("ps-1");
    expect(container.textContent).toContain("scripts/helper.py");
    expect(container.textContent).toContain("scripts/deploy.sh");
    expect(container.textContent).toContain("Import Skill (.md / .zip)");
    expect(container.textContent).toContain("Export Skill .zip");
  });
});

describe("RoomWorkspacePage Full-Room Drag-and-Drop", () => {
  it("shows full-room drop overlay on file drag and ingests + auto-attaches dropped files", async () => {
    const room: Room = {
      id: "room-dnd",
      name: "Drop Room",
      description: "",
      systemInstructions: "",
      defaultSearchScope: [],
      enabledSkillIds: [],
      enabledMcpIds: [],
      autoRunPython: false,
      createdAt: "2026-12-07T00:00:00Z",
      updatedAt: "2026-12-07T00:00:00Z",
    };
    const chat: Chat = {
      id: "chat-dnd",
      roomId: "room-dnd",
      title: "Main Chat",
      attachedArtifactIds: [],
      createdAt: "2026-12-07T00:00:00Z",
      updatedAt: "2026-12-07T00:00:00Z",
    };
    const droppedArtifact: Artifact = {
      id: "art-drop-1",
      roomId: "room-dnd",
      name: "metrics.csv",
      mimeType: "text/csv",
      kind: "csv",
      currentVersion: 1,
      sha256: "xyz",
      sizeBytes: 64,
      createdBy: "user",
      createdAt: "2026-12-07T00:00:00Z",
      updatedAt: "2026-12-07T00:00:00Z",
    };
    const updateChatMock = vi.fn(async () => chat);
    ingestUploadedFileMock.mockResolvedValue(droppedArtifact);

    const ctx = createMockContext({
      repo: {
        getRoom: vi.fn(async () => room),
        listChats: vi.fn(async () => [chat]),
        listArtifacts: vi.fn(async () => [droppedArtifact]),
        listPinnedDocs: vi.fn(async () => []),
        listMessages: vi.fn(async () => []),
        listPersonalSkills: vi.fn(async () => []),
        updateChat: updateChatMock,
      } as unknown as WorkbenchContextValue["repo"],
    });

    await render(
      <MemoryRouter initialEntries={["/rooms/room-dnd/chats/chat-dnd"]}>
        <WorkbenchContext.Provider value={ctx}>
          <Routes>
            <Route path="/rooms/:roomId/chats/:chatId" element={<RoomWorkspacePage />} />
          </Routes>
        </WorkbenchContext.Provider>
      </MemoryRouter>
    );

    const workspaceRoot = container.firstElementChild as HTMLElement;
    expect(workspaceRoot).not.toBeNull();

    const csvFile = new File(["ts,ms\n1,42\n"], "metrics.csv", { type: "text/csv" });
    const dragEnterEv = new Event("dragenter", { bubbles: true, cancelable: true });
    Object.defineProperty(dragEnterEv, "dataTransfer", {
      value: { types: ["Files"], files: [csvFile] },
    });

    await act(async () => {
      workspaceRoot.dispatchEvent(dragEnterEv);
    });

    const overlay = container.querySelector('[data-testid="room-drop-overlay"]');
    expect(overlay).not.toBeNull();
    expect(overlay?.textContent).toContain(
      "Drop files to add as Room Artifacts & attach to this chat"
    );

    const dropEv = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(dropEv, "dataTransfer", {
      value: { types: ["Files"], files: [csvFile] },
    });
    await act(async () => {
      workspaceRoot.dispatchEvent(dropEv);
    });

    expect(container.querySelector('[data-testid="room-drop-overlay"]')).toBeNull();
    expect(ingestUploadedFileMock).toHaveBeenCalledWith(
      ctx.repo,
      ctx.searchManager,
      expect.objectContaining({ roomId: "room-dnd", file: csvFile })
    );
    expect(updateChatMock).toHaveBeenCalledWith("chat-dnd", {
      attachedArtifactIds: ["art-drop-1"],
    });
  });
});
