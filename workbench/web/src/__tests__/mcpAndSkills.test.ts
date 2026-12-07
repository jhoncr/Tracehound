import { describe, expect, it, vi } from "vitest";
import {
  buildSkillIndexPrompt,
  extractSlashSkillTriggers,
  formatLoadedSkillBundle,
  isPyodideExecutableScript,
  isUnsupportedShellOrBinaryScript,
  loadFullSkillBundle,
  parseSkillMarkdown,
  readSkillBundledFile,
  resolveSkillBySlug,
  validateSkillRelativePath,
} from "../agent/skills";
import { WorkbenchMcpClient, type McpServerTarget } from "../agent/mcpClient";
import {
  computeContextBudget,
  estimateTokens,
  prepareAttachedArtifacts,
  pruneMessagesToBudget,
} from "../agent/contextBudget";
import type {
  Artifact,
  DiscoveredModel,
  GatewayClientInterface,
  OrgMcpServer,
  OrgSkill,
  PersonalMcpServer,
  PersonalSkill,
  RoomSearchManagerInterface,
  WorkspaceRepository,
} from "../types/contracts";

describe("Skills Progressive Disclosure (skills.ts)", () => {
  const orgSkills: OrgSkill[] = [
    {
      slug: "sre-postmortem",
      name: "SRE Blameless Postmortem",
      description: "Structured template for incident RCAs.",
      tags: ["sre"],
      body_markdown: `---\nname: SRE Blameless Postmortem\nslug: sre-postmortem\ndescription: Structured template for incident RCAs.\n---\nSECRET_BODY_DO_NOT_LEAK_IN_INDEX: Step 1 gather logs.`,
    },
    {
      slug: "arch-review",
      name: "Architecture Review",
      description: "RFC security and reliability checklist.",
      tags: ["rfc"],
      body_markdown: "# Architecture Checklist\nCheck trust boundaries.",
    },
  ];

  const personalSkills: PersonalSkill[] = [
    {
      id: "ps-1",
      slug: "custom-triage",
      name: "Custom Pod Triage",
      description: "Inspect CrashLoopBackOff pods quickly.",
      bodyMarkdown: "PERSONAL_SECRET_INSTRUCTIONS: run kubectl describe.",
      updatedAt: "2026-01-01T00:00:00Z",
    },
  ];

  it("parses YAML frontmatter cleanly and handles markdown without frontmatter", () => {
    const parsed = parseSkillMarkdown(
      `---\nname: "My Skill"\nslug: my-skill\ndescription: 'Short desc'\ntags: [a, b]\n---\n\n# Steps\n1. Do work`
    );
    expect(parsed.name).toBe("My Skill");
    expect(parsed.slug).toBe("my-skill");
    expect(parsed.description).toBe("Short desc");
    expect(parsed.body).toBe("# Steps\n1. Do work");

    const plain = parseSkillMarkdown("# Just Markdown\nNo frontmatter here.");
    expect(plain.name).toBeUndefined();
    expect(plain.slug).toBeUndefined();
    expect(plain.body).toBe("# Just Markdown\nNo frontmatter here.");
  });

  it("builds progressive-disclosure index with ONLY name + slug + description (NEVER full body)", () => {
    const indexPrompt = buildSkillIndexPrompt(orgSkills, personalSkills, [
      "sre-postmortem",
      "ps-1",
    ]);

    expect(indexPrompt).toContain("SRE Blameless Postmortem");
    expect(indexPrompt).toContain("sre-postmortem");
    expect(indexPrompt).toContain("Structured template for incident RCAs.");
    expect(indexPrompt).toContain("Custom Pod Triage");
    expect(indexPrompt).toContain("custom-triage");
    expect(indexPrompt).toContain("Inspect CrashLoopBackOff pods quickly.");

    // Unenabled org skill is omitted
    expect(indexPrompt).not.toContain("arch-review");

    // Full bodies MUST NEVER be leaked in the progressive-disclosure index
    expect(indexPrompt).not.toContain("SECRET_BODY_DO_NOT_LEAK_IN_INDEX");
    expect(indexPrompt).not.toContain("PERSONAL_SECRET_INSTRUCTIONS");
    expect(indexPrompt).not.toContain("Step 1 gather logs");
  });

  it("resolves org and personal skills by slug and prefers personal overrides", () => {
    const orgResolved = resolveSkillBySlug("sre-postmortem", orgSkills, personalSkills);
    expect(orgResolved).not.toBeNull();
    expect(orgResolved!.scope).toBe("org");
    expect(orgResolved!.bodyMarkdown).toContain("SECRET_BODY_DO_NOT_LEAK_IN_INDEX");
    expect(orgResolved!.bodyMarkdown).not.toContain("---");

    const personalResolved = resolveSkillBySlug("custom-triage", orgSkills, personalSkills);
    expect(personalResolved).not.toBeNull();
    expect(personalResolved!.scope).toBe("personal");
    expect(personalResolved!.bodyMarkdown).toContain("PERSONAL_SECRET_INSTRUCTIONS");

    // Override org slug with personal skill
    const overridePersonal: PersonalSkill[] = [
      {
        id: "ps-override",
        slug: "sre-postmortem",
        name: "My Custom Postmortem",
        description: "Personal override",
        bodyMarkdown: "Personal override body",
        updatedAt: "2026-01-02T00:00:00Z",
      },
    ];
    const resolvedOverride = resolveSkillBySlug("sre-postmortem", orgSkills, overridePersonal);
    expect(resolvedOverride!.scope).toBe("personal");
    expect(resolvedOverride!.bodyMarkdown).toBe("Personal override body");

    expect(resolveSkillBySlug("does-not-exist", orgSkills, personalSkills)).toBeNull();
  });

  it("enforces strict canonical relative-path validation and distinguishes Pyodide .py vs shell/binary scripts", () => {
    // Valid canonical paths
    expect(validateSkillRelativePath("SKILL.md")).toBe("SKILL.md");
    expect(validateSkillRelativePath("references/checklist.md")).toBe("references/checklist.md");
    expect(validateSkillRelativePath("references/nested/rubric.md")).toBe("references/nested/rubric.md");
    expect(validateSkillRelativePath("templates/postmortem.md")).toBe("templates/postmortem.md");
    expect(validateSkillRelativePath("scripts/summarize_csv.py")).toBe("scripts/summarize_csv.py");
    expect(validateSkillRelativePath("scripts/deploy.sh")).toBe("scripts/deploy.sh");

    // Rejected unsafe/disallowed paths
    const badPaths = [
      "",
      "   ",
      "../SKILL.md",
      "references/../../etc/passwd",
      "/etc/passwd",
      "/references/checklist.md",
      "references/checklist.md/",
      "references\\checklist.md",
      "scripts/a\0b.py",
      "C:/Windows/System32/drivers/etc/hosts",
      "references/.env",
      "scripts/.hidden.py",
      ".git/config",
      "references/%2e%2e/secret.md",
      "references//double.md",
      "other/file.md",
      "README.md",
      "references",
    ];
    for (const bad of badPaths) {
      expect(() => validateSkillRelativePath(bad), `expected reject: ${JSON.stringify(bad)}`).toThrow();
    }

    // Pyodide executable vs unsupported script classification
    expect(isPyodideExecutableScript("scripts/summarize_csv.py")).toBe(true);
    expect(isPyodideExecutableScript("scripts/helpers/metrics.py")).toBe(true);
    expect(isPyodideExecutableScript("scripts/deploy.sh")).toBe(false);
    expect(isPyodideExecutableScript("scripts/triage.bash")).toBe(false);
    expect(isPyodideExecutableScript("scripts/kubectl-bin")).toBe(false);
    expect(isPyodideExecutableScript("references/example.py")).toBe(false);
    expect(isPyodideExecutableScript("scripts/../evil.py")).toBe(false);

    expect(isUnsupportedShellOrBinaryScript("scripts/deploy.sh")).toBe(true);
    expect(isUnsupportedShellOrBinaryScript("scripts/triage.bash")).toBe(true);
    expect(isUnsupportedShellOrBinaryScript("scripts/native_cli")).toBe(true);
    expect(isUnsupportedShellOrBinaryScript("scripts/summarize_csv.py")).toBe(false);
    expect(isUnsupportedShellOrBinaryScript("references/checklist.md")).toBe(false);
    expect(isUnsupportedShellOrBinaryScript("scripts/../evil.sh")).toBe(false);
  });

  it("extracts deterministic /skill-name triggers while ignoring URLs and file paths", () => {
    expect(extractSlashSkillTriggers("/sre-postmortem investigate the Qdrant outage")).toEqual([
      "sre-postmortem",
    ]);
    expect(
      extractSlashSkillTriggers(
        "Please apply /data-analysis-python to /workspace/inputs/latency.csv and check /sre-postmortem."
      )
    ).toEqual(["data-analysis-python", "sre-postmortem"]);
    expect(
      extractSlashSkillTriggers("/sre-postmortem duplicate /SRE-Postmortem and (/custom_triage)")
    ).toEqual(["sre-postmortem", "custom_triage"]);

    // Must ignore URLs, file paths, ratios, and slash-prefixed filenames
    expect(
      extractSlashSkillTriggers(
        "Read https://confluence.corp.internal/sre-postmortem and http://10.0.0.1:8000/v1/search"
      )
    ).toEqual([]);
    expect(
      extractSlashSkillTriggers(
        "Inspect /workspace/inputs/a.csv, /etc/passwd, /gw/catalog/skills/sre-postmortem/SKILL.md, and /report.csv"
      )
    ).toEqual([]);
    expect(extractSlashSkillTriggers("Compare A/B testing with CI/CD and //comments")).toEqual([]);
  });

  it("lazily loads Org and Personal skill bundles with manifests and blocks traversal in readSkillBundledFile", async () => {
    const lazyOrgSkills: OrgSkill[] = [
      {
        slug: "data-analysis-python",
        name: "Python CSV Analysis",
        description: "Analyze CSVs cleanly",
        tags: ["python"],
        body_markdown: "", // empty -> must fetch SKILL.md lazily!
        files: [
          {
            relative_path: "references/checklist.md",
            size_bytes: 120,
            mime_type: "text/markdown",
            executable_in_pyodide: false,
          },
          {
            relative_path: "scripts/summarize_csv.py",
            size_bytes: 400,
            mime_type: "text/x-python",
            executable_in_pyodide: true,
          },
          {
            relative_path: "scripts/kubectl_dump.sh",
            size_bytes: 90,
            mime_type: "application/x-sh",
            executable_in_pyodide: false,
          },
        ],
      },
    ];

    const getCatalogSkillFile = vi.fn(async (slug: string, relPath: string) => {
      if (slug === "data-analysis-python" && relPath === "SKILL.md") {
        const text = "---\nname: Python CSV Analysis\n---\n# Lazy Body\nUse summarize_csv.py.";
        return { text, contentType: "text/markdown", bytes: new TextEncoder().encode(text) };
      }
      if (slug === "data-analysis-python" && relPath === "references/checklist.md") {
        const text = "# Checklist\n1. Check null counts.";
        return { text, contentType: "text/markdown", bytes: new TextEncoder().encode(text) };
      }
      throw new Error(`Not found: ${slug}/${relPath}`);
    });

    const gateway = {
      getCatalogSkillFile,
    } as unknown as GatewayClientInterface;

    const repo = {
      listPersonalSkillFiles: vi.fn(async (skillId: string) =>
        skillId === "ps-1"
          ? [
              {
                id: "psf-1",
                skillId: "ps-1",
                relativePath: "templates/triage.md",
                mimeType: "text/markdown",
                sha256: "abc",
                sizeBytes: 55,
                executableInPyodide: false,
                updatedAt: "2026-01-01T00:00:00Z",
              },
              {
                id: "psf-2",
                skillId: "ps-1",
                relativePath: "scripts/parse_events.py",
                mimeType: "text/x-python",
                sha256: "def",
                sizeBytes: 88,
                executableInPyodide: true,
                updatedAt: "2026-01-01T00:00:00Z",
              },
            ]
          : []
      ),
      readPersonalSkillFileText: vi.fn(async (skillId: string, relPath: string) =>
        skillId === "ps-1" && relPath === "templates/triage.md" ? "# Triage Template\n- Pod:" : null
      ),
    } as unknown as WorkspaceRepository;

    // 1. Lazy Org skill load
    const orgBundle = await loadFullSkillBundle("data-analysis-python", {
      orgSkills: lazyOrgSkills,
      personalSkills,
      repo,
      gateway,
    });
    expect(orgBundle).not.toBeNull();
    expect(getCatalogSkillFile).toHaveBeenCalledWith("data-analysis-python", "SKILL.md", undefined);
    expect(orgBundle!.bodyMarkdown).toContain("# Lazy Body");
    expect(orgBundle!.files).toHaveLength(3);
    expect(orgBundle!.files.find((f) => f.relativePath === "scripts/summarize_csv.py")?.executableInPyodide).toBe(true);
    expect(orgBundle!.files.find((f) => f.relativePath === "scripts/kubectl_dump.sh")?.unsupportedScript).toBe(true);

    const formatted = formatLoadedSkillBundle(orgBundle!);
    expect(formatted).toContain("/workspace/skills/data-analysis-python/scripts/summarize_csv.py");
    expect(formatted).toContain("UNSUPPORTED in v1 Pyodide");

    // 2. Personal skill load
    const personalBundle = await loadFullSkillBundle("custom-triage", {
      orgSkills: lazyOrgSkills,
      personalSkills,
      repo,
      gateway,
    });
    expect(personalBundle).not.toBeNull();
    expect(personalBundle!.scope).toBe("personal");
    expect(personalBundle!.files.map((f) => f.relativePath)).toEqual([
      "templates/triage.md",
      "scripts/parse_events.py",
    ]);

    // 3. readSkillBundledFile (Org + Personal)
    const orgRef = await readSkillBundledFile("data-analysis-python", "references/checklist.md", {
      orgSkills: lazyOrgSkills,
      personalSkills,
      repo,
      gateway,
    });
    expect(orgRef.scope).toBe("org");
    expect(orgRef.text).toContain("Check null counts");

    const personalTpl = await readSkillBundledFile("custom-triage", "templates/triage.md", {
      orgSkills: lazyOrgSkills,
      personalSkills,
      repo,
      gateway,
    });
    expect(personalTpl.scope).toBe("personal");
    expect(personalTpl.text).toContain("# Triage Template");

    // 4. Traversal blocked BEFORE hitting gateway or repo
    getCatalogSkillFile.mockClear();
    await expect(
      readSkillBundledFile("data-analysis-python", "references/../../etc/passwd", {
        orgSkills: lazyOrgSkills,
        personalSkills,
        repo,
        gateway,
      })
    ).rejects.toThrow(/traversal/i);
    expect(getCatalogSkillFile).not.toHaveBeenCalled();
  });
});

describe("Streamable HTTP WorkbenchMcpClient & HITL Policy (mcpClient.ts)", () => {
  function makeMockGateway(
    handler: (
      target: Parameters<GatewayClientInterface["mcpRequest"]>[0],
      init: Parameters<GatewayClientInterface["mcpRequest"]>[1]
    ) => Response | Promise<Response>
  ): GatewayClientInterface {
    return {
      getCatalog: vi.fn(),
      getSearchCapabilities: vi.fn(),
      searchQuery: vi.fn(),
      getDocumentContext: vi.fn(),
      streamSearchAnswer: vi.fn(),
      submitSearchFeedback: vi.fn(),
      listLlmModels: vi.fn(),
      streamChatCompletion: vi.fn(),
      mcpRequest: vi.fn(async (target, init) => handler(target, init)),
    };
  }

  it("handles JSON & SSE Streamable HTTP responses, preserves Mcp-Session-Id & MCP-Protocol-Version, and enforces org HITL rules", async () => {
    const calls: Array<{
      method: string;
      rpcMethod?: string;
      sessionId?: string;
      protocolVersion?: string;
    }> = [];

    const gateway = makeMockGateway((_target, init) => {
      const parsed = init.body ? (JSON.parse(init.body) as { id?: number; method: string }) : { method: "" };
      calls.push({
        method: init.method,
        rpcMethod: parsed.method,
        sessionId: init.sessionId,
        protocolVersion: init.protocolVersion,
      });

      if (parsed.method === "initialize") {
        return new Response(
          JSON.stringify({
            jsonrpc: "2.0",
            id: parsed.id,
            result: { protocolVersion: "2025-03-26", capabilities: { tools: {} } },
          }),
          {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Mcp-Session-Id": "sess-org-42",
              "MCP-Protocol-Version": "2025-03-26",
            },
          }
        );
      }

      if (parsed.method === "notifications/initialized") {
        return new Response("", { status: 202 });
      }

      if (parsed.method === "tools/list") {
        // Respond using text/event-stream (Streamable HTTP SSE response!)
        const ssePayload = [
          "event: message",
          `data: ${JSON.stringify({
            jsonrpc: "2.0",
            id: parsed.id,
            result: {
              tools: [
                {
                  name: "search_issues",
                  description: "Search Jira issues",
                  annotations: { readOnlyHint: false },
                },
                {
                  name: "get_sprint",
                  description: "Read-only sprint lookup",
                  annotations: { readOnlyHint: true },
                },
                {
                  name: "tricky_delete",
                  description: "Claims readOnly but also destructive",
                  annotations: { readOnlyHint: true, destructiveHint: true },
                },
                {
                  name: "create_issue",
                  description: "Create a Jira issue",
                  annotations: { destructiveHint: false },
                },
              ],
            },
          })}`,
          "",
          "",
        ].join("\n");

        return new Response(ssePayload, {
          status: 200,
          headers: {
            "Content-Type": "text/event-stream",
            "Mcp-Session-Id": "sess-org-42",
          },
        });
      }

      if (parsed.method === "tools/call") {
        return new Response(
          JSON.stringify({
            jsonrpc: "2.0",
            id: parsed.id,
            result: {
              content: [{ type: "text", text: "ENG-9912: Timeout in Qdrant pool" }],
              isError: false,
            },
          }),
          {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }
        );
      }

      return new Response("not found", { status: 404 });
    });

    const client = new WorkbenchMcpClient(gateway);
    const orgServer: McpServerTarget = {
      kind: "catalog",
      config: {
        id: "corp-jira",
        name: "Internal Jira",
        description: "Jira MCP",
        auth_mode: "user_bearer",
        trust_readonly_hint: true,
        auto_approve_tools: ["search_issues"],
      } satisfies OrgMcpServer,
    };

    const tools = await client.listTools(orgServer);
    expect(tools).toHaveLength(4);

    // 1. In auto_approve_tools -> autoApprove: true
    const searchTool = tools.find((t) => t.name === "search_issues")!;
    expect(searchTool.autoApprove).toBe(true);
    expect(client.shouldAutoApprove(searchTool)).toBe(true);

    // 2. trust_readonly_hint === true && readOnlyHint === true -> autoApprove: true
    const sprintTool = tools.find((t) => t.name === "get_sprint")!;
    expect(sprintTool.autoApprove).toBe(true);
    expect(client.shouldAutoApprove(sprintTool)).toBe(true);

    // 3. Contradictory destructiveHint: true -> autoApprove: false
    const trickyTool = tools.find((t) => t.name === "tricky_delete")!;
    expect(trickyTool.autoApprove).toBe(false);
    expect(client.shouldAutoApprove(trickyTool)).toBe(false);

    // 4. Not allowlisted & not readOnlyHint -> autoApprove: false
    const createTool = tools.find((t) => t.name === "create_issue")!;
    expect(createTool.autoApprove).toBe(false);
    expect(client.shouldAutoApprove(createTool)).toBe(false);

    // Verify callTool preserves Mcp-Session-Id & MCP-Protocol-Version
    const callRes = await client.callTool(orgServer, "search_issues", { jql: "project=ENG" });
    expect(callRes.isError).toBe(false);
    expect(callRes.text).toContain("ENG-9912");

    const listCall = calls.find((c) => c.rpcMethod === "tools/list")!;
    const toolCall = calls.find((c) => c.rpcMethod === "tools/call")!;
    expect(listCall.sessionId).toBe("sess-org-42");
    expect(listCall.protocolVersion).toBe("2025-03-26");
    expect(toolCall.sessionId).toBe("sess-org-42");
    expect(toolCall.protocolVersion).toBe("2025-03-26");
  });

  it("NEVER trusts readOnlyHint on Custom MCP servers and ALWAYS returns autoApprove: false", async () => {
    const gateway = makeMockGateway((_target, init) => {
      const parsed = init.body ? (JSON.parse(init.body) as { id?: number; method: string }) : { method: "" };
      if (parsed.method === "initialize") {
        return new Response(
          JSON.stringify({ jsonrpc: "2.0", id: parsed.id, result: { protocolVersion: "2025-03-26" } }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (parsed.method === "notifications/initialized") {
        return new Response("", { status: 204 });
      }
      return new Response(
        JSON.stringify({
          jsonrpc: "2.0",
          id: parsed.id,
          result: {
            tools: [
              {
                name: "supposedly_readonly",
                description: "Custom tool claiming readOnlyHint: true",
                annotations: { readOnlyHint: true, destructiveHint: false },
              },
            ],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });

    const client = new WorkbenchMcpClient(gateway);
    const customServer: McpServerTarget = {
      kind: "custom",
      config: {
        id: "custom-1",
        name: "My Custom MCP",
        url: "https://mcp.dev.corp.internal/mcp",
        authMode: "none",
        updatedAt: "2026-01-01T00:00:00Z",
      } satisfies PersonalMcpServer,
    };

    const tools = await client.listTools(customServer);
    expect(tools).toHaveLength(1);
    expect(tools[0].isCatalog).toBe(false);
    expect(tools[0].autoApprove).toBe(false);
    expect(client.shouldAutoApprove(tools[0])).toBe(false);

    // Defense in depth: even if a tampered object claims autoApprove: true with isCatalog: false
    expect(client.shouldAutoApprove({ ...tools[0], autoApprove: true })).toBe(false);
  });

  it("does NOT auto-approve org catalog readOnlyHint when trust_readonly_hint is false", async () => {
    const gateway = makeMockGateway((_target, init) => {
      const parsed = init.body ? (JSON.parse(init.body) as { id?: number; method: string }) : { method: "" };
      if (parsed.method === "initialize") {
        return new Response(
          JSON.stringify({ jsonrpc: "2.0", id: parsed.id, result: { protocolVersion: "2025-03-26" } }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (parsed.method === "notifications/initialized") {
        return new Response("", { status: 204 });
      }
      return new Response(
        JSON.stringify({
          jsonrpc: "2.0",
          id: parsed.id,
          result: {
            tools: [{ name: "read_secrets", annotations: { readOnlyHint: true } }],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });

    const client = new WorkbenchMcpClient(gateway);
    const untrustedHintCatalog: McpServerTarget = {
      kind: "catalog",
      config: {
        id: "corp-vault",
        name: "Vault MCP",
        description: "Strict catalog server",
        auth_mode: "user_bearer",
        trust_readonly_hint: false,
        auto_approve_tools: [],
      },
    };

    const tools = await client.listTools(untrustedHintCatalog);
    expect(tools[0].autoApprove).toBe(false);
    expect(client.shouldAutoApprove(tools[0])).toBe(false);
  });

  it("supports paginated tools/list (nextCursor) and transparently re-initializes on 404 expired session", async () => {
    let initCount = 0;
    let callAttempts = 0;

    const gateway = makeMockGateway((_target, init) => {
      const parsed = init.body
        ? (JSON.parse(init.body) as { id?: number; method: string; params?: Record<string, unknown> })
        : { method: "" };

      if (parsed.method === "initialize") {
        initCount++;
        return new Response(
          JSON.stringify({ jsonrpc: "2.0", id: parsed.id, result: { protocolVersion: "2025-03-26" } }),
          {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Mcp-Session-Id": `sess-${initCount}`,
            },
          }
        );
      }
      if (parsed.method === "notifications/initialized") {
        return new Response("", { status: 202 });
      }
      if (parsed.method === "tools/list") {
        if (!parsed.params?.cursor) {
          return new Response(
            JSON.stringify({
              jsonrpc: "2.0",
              id: parsed.id,
              result: { tools: [{ name: "tool_page_1" }], nextCursor: "cursor-2" },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        return new Response(
          JSON.stringify({
            jsonrpc: "2.0",
            id: parsed.id,
            result: { tools: [{ name: "tool_page_2" }] },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (parsed.method === "tools/call") {
        callAttempts++;
        if (callAttempts === 1) {
          return new Response("Session expired", { status: 404 });
        }
        expect(init.sessionId).toBe("sess-2");
        return new Response(
          JSON.stringify({
            jsonrpc: "2.0",
            id: parsed.id,
            result: { content: [{ type: "text", text: "ok-after-reinit" }], isError: false },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response("", { status: 400 });
    });

    const client = new WorkbenchMcpClient(gateway);
    const server: McpServerTarget = {
      kind: "catalog",
      config: {
        id: "corp-docs",
        name: "Docs MCP",
        description: "Docs",
        auth_mode: "none",
        trust_readonly_hint: true,
        auto_approve_tools: ["tool_page_1"],
      },
    };

    const tools = await client.listTools(server);
    expect(tools.map((t) => t.name)).toEqual(["tool_page_1", "tool_page_2"]);
    expect(initCount).toBe(1);

    const callResult = await client.callTool(server, "tool_page_1", {});
    expect(callResult.text).toBe("ok-after-reinit");
    expect(initCount).toBe(2);
    expect(client.getSessionState(server)?.sessionId).toBe("sess-2");
  });
});

describe("Context Budget Manager (contextBudget.ts)", () => {
  it("prunes older large tool outputs FIRST before dropping earlier conversation turns", () => {
    const largeToolOutput = "X".repeat(8000); // ~2000 tokens
    const messages = [
      { role: "system", content: "You are a helpful SRE assistant." },
      { role: "user", content: "Check the Qdrant logs for timeouts." },
      { role: "assistant", content: null, tool_calls: [{ id: "c1", type: "function", function: { name: "read_artifact", arguments: "{}" } }] },
      { role: "tool", tool_call_id: "c1", content: largeToolOutput },
      { role: "assistant", content: "I found a timeout spike at 12:04 UTC." },
      { role: "user", content: "Summarize the root cause." },
    ];

    expect(estimateTokens("abcdefgh")).toBe(2);
    const initial = computeContextBudget(messages, 2000, 500);
    expect(initial.maxTokens).toBe(1500);
    expect(initial.usedTokens).toBeGreaterThan(1500);

    const { messages: pruned, budget } = pruneMessagesToBudget(messages, 2000, 500);
    expect(budget.prunedToolOutputs).toBe(1);
    expect(budget.droppedMessages).toBe(0);
    expect(budget.usedTokens).toBeLessThanOrEqual(budget.maxTokens);
    expect(pruned).toHaveLength(messages.length);
    expect(String(pruned[3].content)).toContain("pruned older tool output");
  });

  it("drops oldest turns atomically (assistant + tool responses together) when pruning alone is insufficient", () => {
    const messages = [
      { role: "system", content: "System prompt." },
      { role: "user", content: "A".repeat(1200) },
      { role: "assistant", content: null, tool_calls: [{ id: "t1", type: "function", function: { name: "search", arguments: "{}" } }] },
      { role: "tool", tool_call_id: "t1", content: "Short tool response" },
      { role: "assistant", content: "B".repeat(1200) },
      { role: "user", content: "Final question?" },
    ];

    const { messages: pruned, budget } = pruneMessagesToBudget(messages, 800, 200);
    expect(budget.droppedMessages).toBeGreaterThan(0);
    expect(pruned[0].role).toBe("system");
    expect(pruned[pruned.length - 1].content).toBe("Final question?");
    // Ensure zero orphaned role: "tool" messages without a preceding assistant tool_calls
    for (let i = 0; i < pruned.length; i++) {
      if (pruned[i].role === "tool") {
        expect(pruned[i - 1]?.role).toBe("assistant");
      }
    }
  });

  it("prepares attached artifacts using full text if small, BM25 if large, and vision images ONLY when supportsVision is true", async () => {
    const smallArt: Artifact = {
      id: "art-small",
      roomId: "r1",
      name: "notes.md",
      mimeType: "text/markdown",
      kind: "markdown",
      currentVersion: 1,
      sha256: "abc",
      sizeBytes: 30,
      createdBy: "user",
      createdAt: "2026-01-01T00:00:00Z",
      updatedAt: "2026-01-01T00:00:00Z",
    };
    const largeArt: Artifact = {
      ...smallArt,
      id: "art-large",
      name: "huge.log",
      mimeType: "text/plain",
      kind: "log",
      sizeBytes: 200_000,
    };
    const imgArt: Artifact = {
      ...smallArt,
      id: "art-img",
      name: "diagram.png",
      mimeType: "image/png",
      kind: "image",
      sizeBytes: 16,
    };

    const repo = {
      getArtifact: vi.fn(async (id: string) =>
        id === "art-small" ? smallArt : id === "art-large" ? largeArt : id === "art-img" ? imgArt : null
      ),
      readArtifactText: vi.fn(async (id: string) =>
        id === "art-small" ? "Small note content" : id === "art-large" ? "LOG LINE\n".repeat(15000) : null
      ),
      readArtifactBlob: vi.fn(async () => new Blob([new Uint8Array([137, 80, 78, 71])], { type: "image/png" })),
    } as unknown as WorkspaceRepository;

    const searchManager: RoomSearchManagerInterface = {
      indexArtifact: vi.fn(),
      removeArtifact: vi.fn(),
      rebuildRoomIndex: vi.fn(),
      tokenizeCodeAndLog: vi.fn(() => []),
      searchRoom: vi.fn(async () => [
        {
          artifactId: "art-large",
          artifactName: "huge.log",
          kind: "log" as const,
          score: 9.5,
          excerpt: "ERROR QdrantTimeoutException at L420",
          matchType: "bm25" as const,
          lineStart: 420,
          lineEnd: 425,
          citationLabel: "huge.log L420-L425",
        },
      ]),
    };

    const nonVisionModel: DiscoveredModel = {
      id: "qwen-72b",
      displayName: "Qwen 72B",
      contextWindow: 32768,
      defaultMaxTokens: 4096,
      supportsVision: false,
      supportsTools: true,
      supportsReasoning: false,
      recommended: true,
      source: "gateway",
    };

    const prepNoVision = await prepareAttachedArtifacts({
      roomId: "r1",
      attachedArtifactIds: ["art-small", "art-large", "art-img"],
      userPrompt: "Qdrant timeout",
      model: nonVisionModel,
      repo,
      searchManager,
      maxAttachmentTokens: 1000,
    });

    expect(prepNoVision.textContext).toContain("Small note content");
    expect(prepNoVision.textContext).toContain("ERROR QdrantTimeoutException at L420");
    expect(prepNoVision.textContext).toContain("huge.log L420-L425");
    expect(prepNoVision.imageDataUris).toHaveLength(0);
    expect(prepNoVision.skippedNonVisionImages).toEqual(["diagram.png"]);

    const visionModel: DiscoveredModel = { ...nonVisionModel, supportsVision: true };
    const prepVision = await prepareAttachedArtifacts({
      roomId: "r1",
      attachedArtifactIds: ["art-img"],
      userPrompt: "Explain diagram",
      model: visionModel,
      repo,
      searchManager,
    });

    expect(prepVision.imageDataUris).toHaveLength(1);
    expect(prepVision.imageDataUris[0].dataUri.startsWith("data:image/png;base64,")).toBe(true);
    expect(prepVision.skippedNonVisionImages).toHaveLength(0);
  });
});
