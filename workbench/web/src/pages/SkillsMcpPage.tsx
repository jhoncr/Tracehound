import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import type { McpToolDefinition } from "../agent/mcpClient";
import { parseSkillMarkdown } from "../agent/skills";
import {
  AlertTriangleIcon,
  BookOpenIcon,
  CheckIcon,
  CopyIcon,
  KeyIcon,
  LockIcon,
  PlugIcon,
  PlusIcon,
  RefreshIcon,
  ServerIcon,
  ShieldAlertIcon,
  ShieldCheckIcon,
  TrashIcon,
} from "../components/Icons";
import { SafeMarkdown } from "../components/SafeMarkdown";
import { useWorkbench } from "../context/WorkbenchContext";
import type { OrgMcpServer, OrgSkill, PersonalMcpServer, PersonalSkill } from "../types/contracts";
import { copyTextToClipboard } from "../utils/exportCopy";
import { formatDateTime, slugifyName } from "../utils/format";

const SAMPLE_SKILL_MD = `---
name: Custom Analysis Playbook
slug: custom-analysis
description: Reusable step-by-step instructions for analyzing logs, metrics, and docs.
---

# Workflow

1. Inspect attached room artifacts and pinned docs first.
2. Cite exact filenames, line numbers, or PDF page numbers.
3. Produce a concise summary or save a versioned Markdown/HTML artifact.
`;

function buildSkillDocument(skill: PersonalSkill): string {
  const trimmed = skill.bodyMarkdown.trimStart();
  if (trimmed.startsWith("---")) return skill.bodyMarkdown;
  return `---\nname: ${skill.name}\nslug: ${skill.slug}\ndescription: ${skill.description}\n---\n\n${skill.bodyMarkdown}`;
}

export function SkillsMcpPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const initialTab = searchParams.get("tab") === "mcp" ? "mcp" : "skills";
  const [activeTab, setActiveTab] = useState<"skills" | "mcp">(initialTab);

  const { repo, deviceStore, mcpClient, catalog, preferences, workspaceVersion } = useWorkbench();

  // ---- Skills State ----
  const [personalSkills, setPersonalSkills] = useState<PersonalSkill[]>([]);
  const [selectedOrgSkill, setSelectedOrgSkill] = useState<OrgSkill | null>(null);
  const [selectedPersonalSkill, setSelectedPersonalSkill] = useState<PersonalSkill | null>(null);
  const [creatingSkill, setCreatingSkill] = useState(false);
  const [skillMarkdown, setSkillMarkdown] = useState(SAMPLE_SKILL_MD);
  const [skillViewTab, setSkillViewTab] = useState<"edit" | "preview">("edit");
  const [skillSaving, setSkillSaving] = useState(false);
  const [skillNotice, setSkillNotice] = useState<string | null>(null);
  const [skillError, setSkillError] = useState<string | null>(null);
  const [copiedSkill, setCopiedSkill] = useState(false);

  // ---- MCP State ----
  const [personalMcps, setPersonalMcps] = useState<PersonalMcpServer[]>([]);
  const [mcpTokenInputs, setMcpTokenInputs] = useState<Record<string, string>>({});
  const [mcpHasToken, setMcpHasToken] = useState<Record<string, boolean>>({});
  const [testingMcpId, setTestingMcpId] = useState<string | null>(null);
  const [discoveredTools, setDiscoveredTools] = useState<Record<string, McpToolDefinition[]>>({});
  const [mcpTestErrors, setMcpTestErrors] = useState<Record<string, string>>({});
  const [mcpNotice, setMcpNotice] = useState<string | null>(null);

  // Add/Edit Custom MCP form
  const [editingMcpId, setEditingMcpId] = useState<string | null>(null);
  const [customName, setCustomName] = useState("");
  const [customUrl, setCustomUrl] = useState("https://");
  const [customAuthMode, setCustomAuthMode] = useState<"none" | "user_bearer">("none");
  const [customToken, setCustomToken] = useState("");
  const [customError, setCustomError] = useState<string | null>(null);
  const [savingCustomMcp, setSavingCustomMcp] = useState(false);

  const loadPersonalData = useCallback(async () => {
    const [skillsList, mcpList] = await Promise.all([
      repo.listPersonalSkills().catch(() => []),
      repo.listPersonalMcpServers().catch(() => []),
    ]);
    setPersonalSkills(skillsList);
    setPersonalMcps(mcpList);

    const tokenFlags: Record<string, boolean> = {};
    const allIds = [...catalog.mcp_servers.map((s) => s.id), ...mcpList.map((s) => s.id)];
    await Promise.all(
      allIds.map(async (id) => {
        const tok = await deviceStore.getToken(`mcp:${id}`).catch(() => null);
        tokenFlags[id] = Boolean(tok);
      })
    );
    setMcpHasToken(tokenFlags);
  }, [catalog.mcp_servers, deviceStore, repo]);

  useEffect(() => {
    void loadPersonalData();
  }, [loadPersonalData, workspaceVersion]);

  useEffect(() => {
    if (!selectedOrgSkill && !selectedPersonalSkill && !creatingSkill && catalog.skills.length > 0) {
      setSelectedOrgSkill(catalog.skills[0]);
    }
  }, [catalog.skills, creatingSkill, selectedOrgSkill, selectedPersonalSkill]);

  const parsedSkill = useMemo(() => parseSkillMarkdown(skillMarkdown), [skillMarkdown]);

  function switchTab(next: "skills" | "mcp") {
    setActiveTab(next);
    setSearchParams(next === "mcp" ? { tab: "mcp" } : {}, { replace: true });
  }

  function handleSelectOrgSkill(skill: OrgSkill) {
    setSelectedOrgSkill(skill);
    setSelectedPersonalSkill(null);
    setCreatingSkill(false);
    setSkillViewTab("preview");
    setSkillNotice(null);
    setSkillError(null);
  }

  function handleSelectPersonalSkill(skill: PersonalSkill) {
    setSelectedOrgSkill(null);
    setSelectedPersonalSkill(skill);
    setCreatingSkill(false);
    setSkillMarkdown(buildSkillDocument(skill));
    setSkillViewTab("edit");
    setSkillNotice(null);
    setSkillError(null);
  }

  function handleStartNewSkill(seedMarkdown = SAMPLE_SKILL_MD) {
    setSelectedOrgSkill(null);
    setSelectedPersonalSkill(null);
    setCreatingSkill(true);
    setSkillMarkdown(seedMarkdown);
    setSkillViewTab("edit");
    setSkillNotice(null);
    setSkillError(null);
  }

  async function handleSavePersonalSkill(e: React.FormEvent) {
    e.preventDefault();
    const parsed = parseSkillMarkdown(skillMarkdown);
    const derivedName = (parsed.name || "").trim();
    const derivedSlug = slugifyName(parsed.slug || derivedName);
    const derivedDesc = (parsed.description || "").trim();

    if (!derivedName) {
      setSkillError("Frontmatter must define a non-empty `name:` field.");
      return;
    }
    if (!derivedDesc) {
      setSkillError("Frontmatter must define a concise `description:` for progressive disclosure.");
      return;
    }

    setSkillSaving(true);
    setSkillError(null);
    setSkillNotice(null);
    try {
      const saved = await repo.savePersonalSkill({
        id: selectedPersonalSkill?.id,
        slug: derivedSlug,
        name: derivedName,
        description: derivedDesc,
        bodyMarkdown: skillMarkdown,
      });
      setCreatingSkill(false);
      setSelectedPersonalSkill(saved);
      setSkillNotice(`Saved personal skill "${saved.slug}".`);
      await loadPersonalData();
    } catch (err) {
      setSkillError(err instanceof Error ? err.message : "Failed to save personal skill.");
    } finally {
      setSkillSaving(false);
    }
  }

  async function handleDeletePersonalSkill() {
    if (!selectedPersonalSkill) return;
    if (!window.confirm(`Delete personal skill "${selectedPersonalSkill.slug}"?`)) return;
    try {
      await repo.deletePersonalSkill(selectedPersonalSkill.id);
      setSelectedPersonalSkill(null);
      setSkillNotice("Personal skill deleted.");
      await loadPersonalData();
    } catch (err) {
      setSkillError(err instanceof Error ? err.message : "Failed to delete skill.");
    }
  }

  async function handleSaveMcpToken(serverId: string) {
    const token = (mcpTokenInputs[serverId] || "").trim();
    if (!token) return;
    await deviceStore.setToken(
      `mcp:${serverId}`,
      token,
      preferences.tokenPersistenceMode,
      preferences.tokenTtlDays
    );
    setMcpTokenInputs((prev) => ({ ...prev, [serverId]: "" }));
    setMcpHasToken((prev) => ({ ...prev, [serverId]: true }));
    setMcpNotice(`Saved personal bearer token for MCP server "${serverId}" in local device store.`);
    window.setTimeout(() => setMcpNotice(null), 3000);
  }

  async function handleClearMcpToken(serverId: string) {
    await deviceStore.deleteToken(`mcp:${serverId}`);
    setMcpHasToken((prev) => ({ ...prev, [serverId]: false }));
    setMcpNotice(`Cleared stored token for "${serverId}".`);
    window.setTimeout(() => setMcpNotice(null), 3000);
  }

  async function handleTestOrgMcp(srv: OrgMcpServer) {
    setTestingMcpId(srv.id);
    setMcpTestErrors((prev) => ({ ...prev, [srv.id]: "" }));
    try {
      const tools = await mcpClient.listTools({ kind: "catalog", config: srv });
      setDiscoveredTools((prev) => ({ ...prev, [srv.id]: tools }));
    } catch (err) {
      setMcpTestErrors((prev) => ({
        ...prev,
        [srv.id]: err instanceof Error ? err.message : "Failed to list tools from MCP server.",
      }));
    } finally {
      setTestingMcpId(null);
    }
  }

  async function handleTestCustomMcp(srv: PersonalMcpServer) {
    setTestingMcpId(srv.id);
    setMcpTestErrors((prev) => ({ ...prev, [srv.id]: "" }));
    try {
      const tools = await mcpClient.listTools({ kind: "custom", config: srv });
      setDiscoveredTools((prev) => ({ ...prev, [srv.id]: tools }));
    } catch (err) {
      setMcpTestErrors((prev) => ({
        ...prev,
        [srv.id]: err instanceof Error ? err.message : "Failed to list tools from custom MCP.",
      }));
    } finally {
      setTestingMcpId(null);
    }
  }

  async function handleSaveCustomMcp(e: React.FormEvent) {
    e.preventDefault();
    if (!catalog.mcp_policy.allow_custom_urls) return;
    setCustomError(null);

    const trimmedUrl = customUrl.trim();
    if (catalog.mcp_policy.require_https && !trimmedUrl.startsWith("https://")) {
      setCustomError("Custom MCP URLs must use https:// per organization policy.");
      return;
    }

    setSavingCustomMcp(true);
    try {
      const saved = await repo.savePersonalMcpServer({
        id: editingMcpId ?? undefined,
        name: customName.trim(),
        url: trimmedUrl,
        authMode: customAuthMode,
      });
      if (customAuthMode === "user_bearer" && customToken.trim()) {
        await deviceStore.setToken(
          `mcp:${saved.id}`,
          customToken.trim(),
          preferences.tokenPersistenceMode,
          preferences.tokenTtlDays
        );
      }
      setEditingMcpId(null);
      setCustomName("");
      setCustomUrl("https://");
      setCustomAuthMode("none");
      setCustomToken("");
      setMcpNotice(`Saved custom MCP server "${saved.name}".`);
      await loadPersonalData();
    } catch (err) {
      setCustomError(err instanceof Error ? err.message : "Failed to save custom MCP server.");
    } finally {
      setSavingCustomMcp(false);
    }
  }

  async function handleDeleteCustomMcp(srv: PersonalMcpServer) {
    if (!window.confirm(`Delete custom MCP server "${srv.name}"?`)) return;
    await repo.deletePersonalMcpServer(srv.id);
    await deviceStore.deleteToken(`mcp:${srv.id}`).catch(() => {});
    await loadPersonalData();
  }

  const customUrlsAllowed = catalog.mcp_policy.allow_custom_urls;

  return (
    <div className="mx-auto flex w-full max-w-7xl flex-1 flex-col px-4 py-6 sm:px-6">
      <div className="mb-5 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-900">
            Skills &amp; MCP Servers
          </h1>
          <p className="mt-0.5 text-sm text-slate-600">
            Manage read-only organization playbooks, author local <code className="font-mono text-xs">SKILL.md</code>{" "}
            files, and test approved internal Streamable HTTP MCP integrations.
          </p>
        </div>

        <div className="inline-flex rounded-xl border border-slate-200 bg-white p-1 shadow-sm">
          <button
            type="button"
            onClick={() => switchTab("skills")}
            className={`inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 text-xs font-semibold transition ${
              activeTab === "skills"
                ? "bg-indigo-600 text-white shadow-sm"
                : "text-slate-600 hover:text-slate-900"
            }`}
          >
            <BookOpenIcon className="h-3.5 w-3.5" />
            <span>Skills ({catalog.skills.length + personalSkills.length})</span>
          </button>
          <button
            type="button"
            onClick={() => switchTab("mcp")}
            className={`inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 text-xs font-semibold transition ${
              activeTab === "mcp"
                ? "bg-indigo-600 text-white shadow-sm"
                : "text-slate-600 hover:text-slate-900"
            }`}
          >
            <PlugIcon className="h-3.5 w-3.5" />
            <span>MCP Servers ({catalog.mcp_servers.length + personalMcps.length})</span>
          </button>
        </div>
      </div>

      {/* ================= SKILLS TAB ================= */}
      {activeTab === "skills" && (
        <div className="grid flex-1 grid-cols-1 gap-5 lg:grid-cols-[330px_minmax(0,1fr)]">
          {/* Left Skills List */}
          <div className="flex flex-col gap-5 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
            {/* Org Skills */}
            <div>
              <h2 className="mb-2 text-[11px] font-bold uppercase tracking-wider text-slate-400">
                Organization Skills ({catalog.skills.length})
              </h2>
              <div className="space-y-1.5">
                {catalog.skills.map((skill) => {
                  const active = selectedOrgSkill?.slug === skill.slug;
                  return (
                    <button
                      key={skill.slug}
                      type="button"
                      onClick={() => handleSelectOrgSkill(skill)}
                      className={`w-full rounded-lg border p-3 text-left transition ${
                        active
                          ? "border-indigo-300 bg-indigo-50/70 ring-1 ring-indigo-200"
                          : "border-slate-200 bg-white hover:border-indigo-200 hover:bg-slate-50"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-mono text-xs font-bold text-slate-900">
                          {skill.slug}
                        </span>
                        <span className="shrink-0 rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700">
                          Org Read-Only
                        </span>
                      </div>
                      <p className="mt-1 line-clamp-2 text-[11px] text-slate-600">
                        {skill.description}
                      </p>
                    </button>
                  );
                })}
                {catalog.skills.length === 0 && (
                  <p className="py-2 text-xs text-slate-400">No org catalog skills configured.</p>
                )}
              </div>
            </div>

            {/* Personal Skills */}
            <div className="flex-1 border-t border-slate-100 pt-4">
              <div className="mb-2 flex items-center justify-between">
                <h2 className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
                  Personal Skills ({personalSkills.length})
                </h2>
                <button
                  type="button"
                  onClick={() => handleStartNewSkill()}
                  className="inline-flex items-center gap-1 rounded-md bg-indigo-600 px-2 py-1 text-[11px] font-semibold text-white hover:bg-indigo-700"
                >
                  <PlusIcon className="h-3 w-3" />
                  <span>New SKILL.md</span>
                </button>
              </div>
              <div className="space-y-1.5">
                {personalSkills.map((skill) => {
                  const active = !creatingSkill && selectedPersonalSkill?.id === skill.id;
                  return (
                    <button
                      key={skill.id}
                      type="button"
                      onClick={() => handleSelectPersonalSkill(skill)}
                      className={`w-full rounded-lg border p-3 text-left transition ${
                        active
                          ? "border-indigo-300 bg-indigo-50/70 ring-1 ring-indigo-200"
                          : "border-slate-200 bg-white hover:border-indigo-200 hover:bg-slate-50"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-mono text-xs font-bold text-slate-900">
                          {skill.slug}
                        </span>
                        <span className="text-[10px] text-slate-400">Local</span>
                      </div>
                      <p className="mt-1 line-clamp-2 text-[11px] text-slate-600">
                        {skill.description}
                      </p>
                    </button>
                  );
                })}
                {personalSkills.length === 0 && (
                  <p className="py-3 text-xs text-slate-400">
                    No personal skills yet. Create one or fork an Org Skill.
                  </p>
                )}
              </div>
            </div>
          </div>

          {/* Right Skill Viewer / Editor */}
          <div className="flex flex-col rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
            {selectedOrgSkill ? (
              <div className="flex flex-1 flex-col gap-4">
                <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-100 pb-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-base font-bold text-slate-900">
                        {selectedOrgSkill.name}
                      </h2>
                      <span className="rounded bg-indigo-50 px-2 py-0.5 font-mono text-[11px] font-semibold text-indigo-700">
                        {selectedOrgSkill.slug}
                      </span>
                      <span className="rounded bg-slate-100 px-2 py-0.5 text-[10px] font-semibold text-slate-600">
                        Read-Only Org Skill
                      </span>
                    </div>
                    <p className="mt-1 text-xs text-slate-600">{selectedOrgSkill.description}</p>
                    {selectedOrgSkill.tags.length > 0 && (
                      <div className="mt-2 flex flex-wrap gap-1">
                        {selectedOrgSkill.tags.map((t) => (
                          <span
                            key={t}
                            className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600"
                          >
                            #{t}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>

                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={async () => {
                        const ok = await copyTextToClipboard(selectedOrgSkill.body_markdown);
                        if (ok) {
                          setCopiedSkill(true);
                          window.setTimeout(() => setCopiedSkill(false), 1800);
                        }
                      }}
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
                    >
                      {copiedSkill ? (
                        <>
                          <CheckIcon className="h-3.5 w-3.5 text-emerald-600" />
                          <span className="text-emerald-700">Copied</span>
                        </>
                      ) : (
                        <>
                          <CopyIcon className="h-3.5 w-3.5" />
                          <span>Copy SKILL.md</span>
                        </>
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        handleStartNewSkill(
                          selectedOrgSkill.body_markdown.replace(
                            new RegExp(`slug:\\s*${selectedOrgSkill.slug}`),
                            `slug: ${selectedOrgSkill.slug}-custom`
                          )
                        )
                      }
                      className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
                    >
                      <PlusIcon className="h-3.5 w-3.5" />
                      <span>Fork to Personal</span>
                    </button>
                  </div>
                </div>

                <div className="flex-1 overflow-y-auto rounded-xl border border-slate-200 bg-slate-50/50 p-5">
                  <SafeMarkdown
                    content={parseSkillMarkdown(selectedOrgSkill.body_markdown).body}
                  />
                </div>
              </div>
            ) : creatingSkill || selectedPersonalSkill ? (
              <form
                onSubmit={(e) => void handleSavePersonalSkill(e)}
                className="flex flex-1 flex-col gap-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3">
                  <div>
                    <h2 className="text-sm font-bold text-slate-900">
                      {creatingSkill ? "Create Personal SKILL.md" : selectedPersonalSkill?.name}
                    </h2>
                    {selectedPersonalSkill && (
                      <p className="text-[11px] text-slate-400">
                        Updated {formatDateTime(selectedPersonalSkill.updatedAt)}
                      </p>
                    )}
                  </div>

                  <div className="flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-xs">
                    <button
                      type="button"
                      onClick={() => setSkillViewTab("edit")}
                      className={`rounded-md px-2.5 py-1 font-semibold ${
                        skillViewTab === "edit"
                          ? "bg-white text-indigo-700 shadow-sm"
                          : "text-slate-600"
                      }`}
                    >
                      Editor
                    </button>
                    <button
                      type="button"
                      onClick={() => setSkillViewTab("preview")}
                      className={`rounded-md px-2.5 py-1 font-semibold ${
                        skillViewTab === "preview"
                          ? "bg-white text-indigo-700 shadow-sm"
                          : "text-slate-600"
                      }`}
                    >
                      Preview
                    </button>
                  </div>
                </div>

                {/* Live Parsed Frontmatter Summary */}
                <div
                  className={`rounded-xl border px-3.5 py-2.5 text-xs ${
                    parsedSkill.name && parsedSkill.description
                      ? "border-emerald-200 bg-emerald-50/70 text-emerald-900"
                      : "border-amber-200 bg-amber-50 text-amber-900"
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 font-semibold">
                    <span>
                      {parsedSkill.name && parsedSkill.description
                        ? "YAML Frontmatter Ready"
                        : "Add `name:` and `description:` inside --- frontmatter ---"}
                    </span>
                    <span className="font-mono text-[11px] font-normal">
                      slug: {slugifyName(parsedSkill.slug || parsedSkill.name || "unnamed")}
                    </span>
                  </div>
                </div>

                {skillViewTab === "edit" ? (
                  <textarea
                    rows={16}
                    value={skillMarkdown}
                    onChange={(e) => setSkillMarkdown(e.target.value)}
                    spellCheck={false}
                    className="log-scroll w-full flex-1 rounded-xl border border-slate-800 bg-slate-950 p-4 font-mono text-xs leading-relaxed text-slate-100 focus:border-indigo-500 focus:outline-none"
                  />
                ) : (
                  <div className="flex-1 overflow-y-auto rounded-xl border border-slate-200 bg-slate-50/40 p-5">
                    <SafeMarkdown content={parsedSkill.body} />
                  </div>
                )}

                {skillError && (
                  <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                    {skillError}
                  </div>
                )}
                {skillNotice && (
                  <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
                    {skillNotice}
                  </div>
                )}

                <div className="flex items-center justify-between border-t border-slate-100 pt-3">
                  {selectedPersonalSkill ? (
                    <button
                      type="button"
                      onClick={() => void handleDeletePersonalSkill()}
                      className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-100"
                    >
                      <TrashIcon className="h-3.5 w-3.5" />
                      <span>Delete Skill</span>
                    </button>
                  ) : (
                    <span />
                  )}

                  <button
                    type="submit"
                    disabled={skillSaving}
                    className="rounded-xl bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
                  >
                    {skillSaving ? "Saving..." : "Save Personal Skill"}
                  </button>
                </div>
              </form>
            ) : (
              <div className="flex flex-1 flex-col items-center justify-center py-16 text-center">
                <BookOpenIcon className="mb-2 h-8 w-8 text-indigo-400" />
                <p className="text-sm font-semibold text-slate-900">Select or Create a Skill</p>
                <p className="mt-1 max-w-sm text-xs text-slate-500">
                  Enable org or personal skills per room so the agent progressively loads playbooks
                  via <code className="font-mono">load_skill(slug)</code>.
                </p>
              </div>
            )}
          </div>
        </div>
      )}

      {/* ================= MCP SERVERS TAB ================= */}
      {activeTab === "mcp" && (
        <div className="space-y-6">
          {mcpNotice && (
            <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs font-medium text-emerald-800">
              {mcpNotice}
            </div>
          )}

          {/* Approved Org MCP Servers */}
          <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
            <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="flex items-center gap-2 text-sm font-bold text-slate-900">
                  <ShieldCheckIcon className="h-4 w-4 text-indigo-600" />
                  <span>Approved Organization MCP Servers</span>
                </h2>
                <p className="mt-0.5 text-xs text-slate-500">
                  Target URLs are resolved strictly server-side from <code className="font-mono">catalog.yaml</code>{" "}
                  via <code className="font-mono">/gw/mcp/catalog/&#123;id&#125;</code>.
                </p>
              </div>
            </div>

            {catalog.mcp_servers.length === 0 ? (
              <p className="text-xs text-slate-400">
                No approved organization MCP servers configured in catalog.yaml.
              </p>
            ) : (
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                {catalog.mcp_servers.map((srv) => {
                  const tools = discoveredTools[srv.id];
                  const testErr = mcpTestErrors[srv.id];
                  const hasTok = mcpHasToken[srv.id];
                  return (
                    <div
                      key={srv.id}
                      className="flex flex-col justify-between rounded-xl border border-slate-200 bg-slate-50/50 p-4"
                    >
                      <div className="space-y-2.5">
                        <div className="flex items-start justify-between gap-2">
                          <div>
                            <div className="flex flex-wrap items-center gap-1.5">
                              <ServerIcon className="h-4 w-4 text-indigo-600" />
                              <h3 className="text-sm font-bold text-slate-900">{srv.name}</h3>
                              <span className="rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-indigo-700">
                                {srv.id}
                              </span>
                            </div>
                            <p className="mt-1 text-xs text-slate-600">{srv.description}</p>
                          </div>

                          <button
                            type="button"
                            disabled={testingMcpId === srv.id}
                            onClick={() => void handleTestOrgMcp(srv)}
                            className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-indigo-200 bg-white px-2.5 py-1.5 text-xs font-semibold text-indigo-700 hover:bg-indigo-50 disabled:opacity-50"
                          >
                            <RefreshIcon className="h-3.5 w-3.5" />
                            <span>
                              {testingMcpId === srv.id ? "Testing..." : "Test / List Tools"}
                            </span>
                          </button>
                        </div>

                        <div className="flex flex-wrap items-center gap-1.5 text-[10px]">
                          <span className="rounded bg-white px-2 py-0.5 font-medium text-slate-600 ring-1 ring-slate-200">
                            Auth: {srv.auth_mode === "user_bearer" ? "Personal Bearer Token" : "None"}
                          </span>
                          {srv.trust_readonly_hint && (
                            <span className="rounded bg-emerald-50 px-2 py-0.5 font-medium text-emerald-700 ring-1 ring-emerald-200">
                              Trusts readOnlyHint
                            </span>
                          )}
                          {srv.auto_approve_tools.length > 0 && (
                            <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-slate-600">
                              Auto-approve: {srv.auto_approve_tools.join(", ")}
                            </span>
                          )}
                        </div>

                        {/* Optional Per-Server Personal Bearer Token */}
                        {srv.auth_mode === "user_bearer" && (
                          <div className="rounded-lg border border-slate-200 bg-white p-2.5">
                            <div className="mb-1.5 flex items-center justify-between text-[11px]">
                              <span className="inline-flex items-center gap-1 font-semibold text-slate-700">
                                <KeyIcon className="h-3 w-3 text-slate-400" />
                                <span>Personal Bearer Token</span>
                              </span>
                              {hasTok && (
                                <span className="inline-flex items-center gap-2">
                                  <span className="font-semibold text-emerald-700">Saved locally</span>
                                  <button
                                    type="button"
                                    onClick={() => void handleClearMcpToken(srv.id)}
                                    className="text-rose-600 hover:underline"
                                  >
                                    Clear
                                  </button>
                                </span>
                              )}
                            </div>
                            <div className="flex gap-1.5">
                              <input
                                type="password"
                                value={mcpTokenInputs[srv.id] || ""}
                                onChange={(e) =>
                                  setMcpTokenInputs((prev) => ({
                                    ...prev,
                                    [srv.id]: e.target.value,
                                  }))
                                }
                                placeholder={
                                  hasTok ? "Enter new token to rotate..." : "Paste personal bearer token..."
                                }
                                autoComplete="off"
                                className="flex-1 rounded-md border border-slate-300 px-2.5 py-1 font-mono text-xs focus:border-indigo-500 focus:outline-none"
                              />
                              <button
                                type="button"
                                disabled={!(mcpTokenInputs[srv.id] || "").trim()}
                                onClick={() => void handleSaveMcpToken(srv.id)}
                                className="rounded-md bg-slate-800 px-2.5 py-1 text-xs font-semibold text-white hover:bg-slate-900 disabled:opacity-40"
                              >
                                Save
                              </button>
                            </div>
                          </div>
                        )}

                        {testErr && (
                          <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                            {testErr}
                          </div>
                        )}

                        {tools && (
                          <div className="rounded-lg border border-slate-200 bg-white p-3">
                            <p className="mb-1.5 text-[11px] font-semibold text-slate-700">
                              Discovered Tools ({tools.length})
                            </p>
                            {tools.length === 0 ? (
                              <p className="text-[11px] text-slate-400">Server exposed zero tools.</p>
                            ) : (
                              <ul className="max-h-40 space-y-1.5 overflow-y-auto text-xs">
                                {tools.map((t) => (
                                  <li
                                    key={t.name}
                                    className="flex items-start justify-between gap-2 rounded bg-slate-50 px-2 py-1.5"
                                  >
                                    <div className="min-w-0">
                                      <p className="font-mono font-semibold text-slate-900">
                                        {t.name}
                                      </p>
                                      {t.description && (
                                        <p className="line-clamp-1 text-[11px] text-slate-500">
                                          {t.description}
                                        </p>
                                      )}
                                    </div>
                                    <span
                                      className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                                        t.autoApprove
                                          ? "bg-emerald-50 text-emerald-700"
                                          : "bg-amber-50 text-amber-800"
                                      }`}
                                    >
                                      {t.autoApprove ? "Auto" : "HITL"}
                                    </span>
                                  </li>
                                ))}
                              </ul>
                            )}
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {/* Personal Custom MCP Servers (Policy-Gated) */}
          <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
            <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <PlugIcon className="h-4 w-4 text-amber-600" />
                  <h2 className="text-sm font-bold text-slate-900">Personal Custom MCP Servers</h2>
                  {!customUrlsAllowed ? (
                    <span className="inline-flex items-center gap-1 rounded-full bg-rose-100 px-2.5 py-0.5 text-[11px] font-semibold text-rose-800">
                      <LockIcon className="h-3 w-3" />
                      Disabled by Policy
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2.5 py-0.5 text-[11px] font-semibold text-amber-900">
                      <ShieldAlertIcon className="h-3 w-3" />
                      All tools require HITL approval
                    </span>
                  )}
                </div>
                <p className="mt-0.5 text-xs text-slate-500">
                  Proxied through DNS-pinned SSRF guard (<code className="font-mono">/gw/mcp/proxy</code>).
                  Custom servers never trust <code className="font-mono">readOnlyHint</code>.
                </p>
              </div>
            </div>

            {!customUrlsAllowed ? (
              <div className="flex items-start gap-3 rounded-xl border border-amber-200 bg-amber-50/80 p-4 text-xs text-amber-950">
                <AlertTriangleIcon className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
                <div className="space-y-1">
                  <p className="font-semibold">
                    Custom MCP URLs are disabled by your organization&apos;s gateway policy.
                  </p>
                  <p className="text-amber-900">
                    To enable internal custom MCP endpoints, platform admins can set{" "}
                    <code className="font-mono">mcp.allow_custom_urls: true</code> and configure{" "}
                    <code className="font-mono">allowed_domains</code> /{" "}
                    <code className="font-mono">allowed_ports</code> in{" "}
                    <code className="font-mono">gateway.yaml</code>.
                  </p>
                  {catalog.mcp_policy.allowed_domains.length > 0 && (
                    <p className="font-mono text-[11px] text-amber-800">
                      Configured domain allowlist: {catalog.mcp_policy.allowed_domains.join(", ")} (ports:{" "}
                      {catalog.mcp_policy.allowed_ports.join(", ")})
                    </p>
                  )}
                </div>
              </div>
            ) : (
              <div className="space-y-5">
                {/* Add Custom MCP Form */}
                <form
                  onSubmit={(e) => void handleSaveCustomMcp(e)}
                  className="grid grid-cols-1 gap-3 rounded-xl border border-slate-200 bg-slate-50/70 p-4 md:grid-cols-2"
                >
                  <div>
                    <label className="mb-1 block text-xs font-semibold text-slate-700">
                      Server Name *
                    </label>
                    <input
                      type="text"
                      required
                      value={customName}
                      onChange={(e) => setCustomName(e.target.value)}
                      placeholder="e.g. Staging Telemetry MCP"
                      className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs focus:border-indigo-500 focus:outline-none"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-semibold text-slate-700">
                      HTTPS Endpoint URL *
                    </label>
                    <input
                      type="url"
                      required
                      value={customUrl}
                      onChange={(e) => setCustomUrl(e.target.value)}
                      placeholder="https://my-mcp.corp.internal/mcp"
                      className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-xs focus:border-indigo-500 focus:outline-none"
                    />
                    {catalog.mcp_policy.allowed_domains.length > 0 && (
                      <p className="mt-1 text-[10px] text-slate-500">
                        Allowed: {catalog.mcp_policy.allowed_domains.join(", ")} &middot; Ports:{" "}
                        {catalog.mcp_policy.allowed_ports.join(", ")}
                      </p>
                    )}
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-semibold text-slate-700">
                      Authentication
                    </label>
                    <select
                      value={customAuthMode}
                      onChange={(e) =>
                        setCustomAuthMode(e.target.value as "none" | "user_bearer")
                      }
                      className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs focus:border-indigo-500 focus:outline-none"
                    >
                      <option value="none">None</option>
                      <option value="user_bearer">Personal Bearer Token</option>
                    </select>
                  </div>
                  {customAuthMode === "user_bearer" && (
                    <div>
                      <label className="mb-1 block text-xs font-semibold text-slate-700">
                        Personal Bearer Token (Device-Local Only)
                      </label>
                      <input
                        type="password"
                        value={customToken}
                        onChange={(e) => setCustomToken(e.target.value)}
                        autoComplete="off"
                        placeholder="Stored in isolated credential store"
                        className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-xs focus:border-indigo-500 focus:outline-none"
                      />
                    </div>
                  )}

                  {customError && (
                    <div className="md:col-span-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                      {customError}
                    </div>
                  )}

                  <div className="flex items-center justify-end gap-2 md:col-span-2">
                    {editingMcpId && (
                      <button
                        type="button"
                        onClick={() => {
                          setEditingMcpId(null);
                          setCustomName("");
                          setCustomUrl("https://");
                          setCustomAuthMode("none");
                          setCustomToken("");
                        }}
                        className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-600"
                      >
                        Cancel Edit
                      </button>
                    )}
                    <button
                      type="submit"
                      disabled={savingCustomMcp}
                      className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                    >
                      <PlusIcon className="h-3.5 w-3.5" />
                      <span>
                        {savingCustomMcp
                          ? "Saving..."
                          : editingMcpId
                          ? "Update Custom MCP"
                          : "Add Custom MCP"}
                      </span>
                    </button>
                  </div>
                </form>

                {/* Saved Personal MCP Servers List */}
                {personalMcps.length > 0 && (
                  <div className="space-y-3">
                    {personalMcps.map((srv) => {
                      const tools = discoveredTools[srv.id];
                      const testErr = mcpTestErrors[srv.id];
                      return (
                        <div
                          key={srv.id}
                          className="rounded-xl border border-slate-200 bg-white p-4"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="min-w-0">
                              <p className="text-sm font-bold text-slate-900">{srv.name}</p>
                              <p className="truncate font-mono text-xs text-slate-500">{srv.url}</p>
                            </div>
                            <div className="flex items-center gap-2">
                              <button
                                type="button"
                                disabled={testingMcpId === srv.id}
                                onClick={() => void handleTestCustomMcp(srv)}
                                className="inline-flex items-center gap-1 rounded-lg border border-indigo-200 bg-indigo-50 px-2.5 py-1.5 text-xs font-semibold text-indigo-700 hover:bg-indigo-100 disabled:opacity-50"
                              >
                                <RefreshIcon className="h-3.5 w-3.5" />
                                <span>
                                  {testingMcpId === srv.id ? "Testing..." : "Test / List Tools"}
                                </span>
                              </button>
                              <button
                                type="button"
                                onClick={() => void handleDeleteCustomMcp(srv)}
                                className="rounded-lg border border-slate-200 p-1.5 text-slate-400 hover:border-rose-200 hover:bg-rose-50 hover:text-rose-600"
                                aria-label={`Delete ${srv.name}`}
                              >
                                <TrashIcon className="h-3.5 w-3.5" />
                              </button>
                            </div>
                          </div>

                          {testErr && (
                            <div className="mt-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                              {testErr}
                            </div>
                          )}

                          {tools && (
                            <div className="mt-3 rounded-lg border border-slate-200 bg-slate-50 p-3">
                              <p className="mb-1.5 text-[11px] font-semibold text-slate-700">
                                Discovered Tools ({tools.length}) — All require HITL approval
                              </p>
                              <div className="flex flex-wrap gap-1.5">
                                {tools.map((t) => (
                                  <span
                                    key={t.name}
                                    className="rounded bg-white px-2 py-0.5 font-mono text-[11px] text-slate-800 ring-1 ring-slate-200"
                                  >
                                    {t.name}
                                  </span>
                                ))}
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
