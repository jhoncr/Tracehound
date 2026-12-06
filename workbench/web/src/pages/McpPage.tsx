import React, { useCallback, useEffect, useState } from "react";
import {
  createMcpServer,
  deleteMcpServer,
  deleteMcpUserSecret,
  listMcpServers,
  saveMcpUserSecret,
  testMcpServer,
} from "../api/client";
import type { McpServer, McpTestResponse, McpTransport } from "../api/types";
import {
  AlertTriangleIcon,
  CheckIcon,
  CloseIcon,
  KeyIcon,
  PlugIcon,
  PlusIcon,
  RefreshIcon,
  ShieldCheckIcon,
  TrashIcon,
} from "../components/Icons";
import { useAuth } from "../hooks/AuthContext";

export function McpPage() {
  const { user } = useAuth();
  const [servers, setServers] = useState<McpServer[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Add Custom MCP modal
  const [addOpen, setAddOpen] = useState(false);
  const [name, setName] = useState("");
  const [url, setUrl] = useState("https://");
  const [transport, setTransport] = useState<McpTransport>("streamable_http");
  const [authMode, setAuthMode] = useState<"user_secret" | "none">("user_secret");
  const [visibility, setVisibility] = useState<"private" | "org_wide">("private");
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  // Per-user secret modal (never echoed back)
  const [secretTarget, setSecretTarget] = useState<McpServer | null>(null);
  const [secretValue, setSecretValue] = useState("");
  const [savingSecret, setSavingSecret] = useState(false);
  const [secretError, setSecretError] = useState<string | null>(null);

  // Live Test Connection results per server ID
  const [testingId, setTestingId] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, McpTestResponse>>({});

  const refreshServers = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await listMcpServers();
      setServers(res.items ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load MCP servers.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshServers();
  }, [refreshServers]);

  const orgCatalog = servers.filter((s) => s.is_org_catalog);
  const customServers = servers.filter((s) => !s.is_org_catalog);

  async function handleCreateCustom(e: React.FormEvent) {
    e.preventDefault();
    setCreateError(null);
    const trimmedUrl = url.trim();
    if (!/^https?:\/\//i.test(trimmedUrl)) {
      setCreateError("MCP endpoint URL must start with https:// (or http:// in local dev).");
      return;
    }
    setCreating(true);
    try {
      await createMcpServer({
        name: name.trim(),
        url: trimmedUrl,
        transport,
        auth_mode: authMode,
        visibility,
      });
      setAddOpen(false);
      setName("");
      setUrl("https://");
      await refreshServers();
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Failed to register custom MCP server.");
    } finally {
      setCreating(false);
    }
  }

  async function handleSaveSecret(e: React.FormEvent) {
    e.preventDefault();
    if (!secretTarget || !secretValue.trim()) return;
    setSavingSecret(true);
    setSecretError(null);
    try {
      await saveMcpUserSecret(secretTarget.id, secretValue.trim());
      setSecretValue("");
      setSecretTarget(null);
      await refreshServers();
    } catch (err) {
      setSecretError(err instanceof Error ? err.message : "Failed to store encrypted secret.");
    } finally {
      setSavingSecret(false);
    }
  }

  async function handleRemoveSecret(server: McpServer) {
    if (!window.confirm(`Remove your stored credential for "${server.name}"?`)) return;
    try {
      await deleteMcpUserSecret(server.id);
      await refreshServers();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to remove credential.");
    }
  }

  async function handleTestConnection(server: McpServer) {
    setTestingId(server.id);
    try {
      const result = await testMcpServer(server.id);
      setTestResults((prev) => ({ ...prev, [server.id]: result }));
    } catch (err) {
      setTestResults((prev) => ({
        ...prev,
        [server.id]: {
          ok: false,
          tools: [],
          error: err instanceof Error ? err.message : "Connection test failed.",
        },
      }));
    } finally {
      setTestingId(null);
    }
  }

  async function handleDeleteCustom(server: McpServer) {
    if (!window.confirm(`Delete custom MCP server "${server.name}"?`)) return;
    try {
      await deleteMcpServer(server.id);
      await refreshServers();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete MCP server.");
    }
  }

  function renderServerCard(server: McpServer) {
    const testResult = testResults[server.id];
    const isTesting = testingId === server.id;
    const canDelete = !server.is_org_catalog && (server.owner_subject === user?.subject || user?.is_admin);

    return (
      <div
        key={server.id}
        className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm transition hover:border-indigo-200"
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-sm font-bold text-slate-900">{server.name}</h3>
              {server.is_builtin_tracehound && (
                <span className="rounded-full bg-indigo-600 px-2 py-0.5 text-[10px] font-semibold text-white">
                  Built-in Tracehound
                </span>
              )}
              {server.is_org_catalog && !server.is_builtin_tracehound && (
                <span className="rounded-full bg-indigo-50 px-2 py-0.5 text-[10px] font-semibold text-indigo-700 ring-1 ring-indigo-200">
                  Org-Curated
                </span>
              )}
              <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                {server.transport}
              </span>
              <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                auth: {server.auth_mode}
              </span>
            </div>
            <p className="mt-1 truncate font-mono text-xs text-slate-500">{server.url}</p>

            {server.tool_policy?.auto_approve_tools?.length > 0 && (
              <p className="mt-1.5 text-[11px] text-slate-500">
                Auto-approved read tools:{" "}
                <span className="font-mono text-slate-700">
                  {server.tool_policy.auto_approve_tools.join(", ")}
                </span>
              </p>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {server.auth_mode === "user_secret" && (
              <button
                type="button"
                onClick={() => {
                  setSecretTarget(server);
                  setSecretValue("");
                  setSecretError(null);
                }}
                className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-semibold transition ${
                  server.has_user_credential
                    ? "border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100"
                    : "border-amber-300 bg-amber-50 text-amber-800 hover:bg-amber-100"
                }`}
              >
                <KeyIcon className="h-3.5 w-3.5" />
                <span>{server.has_user_credential ? "Update Secret" : "Set My Secret"}</span>
              </button>
            )}

            <button
              type="button"
              disabled={isTesting}
              onClick={() => void handleTestConnection(server)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-semibold text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50/60 hover:text-indigo-700 disabled:opacity-50"
            >
              <RefreshIcon className={`h-3.5 w-3.5 ${isTesting ? "animate-spin" : ""}`} />
              <span>{isTesting ? "Testing..." : "Test Connection"}</span>
            </button>

            {canDelete && (
              <button
                type="button"
                onClick={() => void handleDeleteCustom(server)}
                className="rounded-lg border border-slate-200 p-1.5 text-slate-400 hover:border-rose-200 hover:bg-rose-50 hover:text-rose-600"
                aria-label={`Delete ${server.name}`}
              >
                <TrashIcon className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Discovered Tools / Test Result */}
        {testResult && (
          <div
            className={`mt-4 rounded-xl border p-3 text-xs ${
              testResult.ok
                ? "border-emerald-200 bg-emerald-50/50"
                : "border-rose-200 bg-rose-50/60"
            }`}
          >
            <div className="flex items-center justify-between gap-2 font-semibold">
              <span
                className={`inline-flex items-center gap-1.5 ${
                  testResult.ok ? "text-emerald-800" : "text-rose-800"
                }`}
              >
                {testResult.ok ? (
                  <>
                    <CheckIcon className="h-3.5 w-3.5 text-emerald-600" />
                    <span>Connected — {testResult.tools.length} tools discovered</span>
                  </>
                ) : (
                  <>
                    <AlertTriangleIcon className="h-3.5 w-3.5 text-rose-600" />
                    <span>Connection failed</span>
                  </>
                )}
              </span>
            </div>

            {testResult.error && (
              <p className="mt-1 font-mono text-[11px] text-rose-700">{testResult.error}</p>
            )}

            {testResult.tools.length > 0 && (
              <div className="mt-2.5 grid grid-cols-1 gap-2 sm:grid-cols-2">
                {testResult.tools.map((tool) => (
                  <div
                    key={tool.name}
                    className="rounded-lg border border-slate-200 bg-white p-2.5"
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-mono text-xs font-semibold text-indigo-700">
                        {tool.name}
                      </span>
                      {tool.read_only_hint && (
                        <span className="rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-700">
                          readOnly
                        </span>
                      )}
                    </div>
                    {tool.description && (
                      <p className="mt-0.5 line-clamp-2 text-[11px] text-slate-600">
                        {tool.description}
                      </p>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-slate-900">
            Internal MCP Servers
          </h1>
          <p className="mt-0.5 text-sm text-slate-600">
            Connect agents to org-curated knowledge servers and allowlisted internal Streamable HTTP
            / SSE MCP endpoints.
          </p>
        </div>

        <button
          type="button"
          onClick={() => {
            setAddOpen(true);
            setCreateError(null);
          }}
          className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-sm transition hover:bg-indigo-700"
        >
          <PlusIcon className="h-4 w-4" />
          <span>Register Custom MCP</span>
        </button>
      </div>

      {error && (
        <div className="mb-5 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error}
        </div>
      )}

      {loading ? (
        <div className="space-y-4">
          {[1, 2].map((k) => (
            <div key={k} className="h-28 animate-pulse rounded-xl border border-slate-200 bg-white" />
          ))}
        </div>
      ) : (
        <div className="space-y-8">
          {/* Org-Curated Catalog */}
          <section>
            <div className="mb-3 flex items-center gap-2">
              <ShieldCheckIcon className="h-4 w-4 text-indigo-600" />
              <h2 className="text-sm font-bold uppercase tracking-wide text-slate-700">
                Org-Curated Catalog ({orgCatalog.length})
              </h2>
            </div>
            <div className="space-y-3">
              {orgCatalog.length === 0 ? (
                <p className="rounded-xl border border-slate-200 bg-white p-5 text-xs text-slate-500">
                  No org-catalog MCP servers configured yet.
                </p>
              ) : (
                orgCatalog.map(renderServerCard)
              )}
            </div>
          </section>

          {/* Custom Internal MCPs */}
          <section>
            <div className="mb-3 flex items-center gap-2">
              <PlugIcon className="h-4 w-4 text-slate-600" />
              <h2 className="text-sm font-bold uppercase tracking-wide text-slate-700">
                Custom Internal MCP Servers ({customServers.length})
              </h2>
            </div>
            <div className="space-y-3">
              {customServers.length === 0 ? (
                <div className="rounded-xl border border-slate-200 bg-white p-6 text-center text-xs text-slate-500">
                  No custom internal MCP servers registered yet. All custom MCP tool calls require
                  explicit human approval before execution.
                </div>
              ) : (
                customServers.map(renderServerCard)
              )}
            </div>
          </section>
        </div>
      )}

      {/* Register Custom MCP Modal */}
      {addOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-labelledby="add-mcp-title"
          onClick={() => setAddOpen(false)}
        >
          <div
            className="w-full max-w-lg rounded-xl border border-slate-200 bg-white shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
              <h2 id="add-mcp-title" className="text-sm font-bold text-slate-900">
                Register Custom Internal MCP Server
              </h2>
              <button
                type="button"
                onClick={() => setAddOpen(false)}
                className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
              >
                <CloseIcon className="h-4 w-4" />
              </button>
            </div>

            <form onSubmit={(e) => void handleCreateCustom(e)} className="space-y-4 p-5">
              <div className="rounded-lg border border-indigo-200 bg-indigo-50/70 px-3 py-2 text-[11px] text-indigo-900">
                <strong>Security Policy:</strong> Only HTTPS endpoints matching corporate
                allowlisted domains (e.g. <code className="font-mono">*.corp.internal</code>) are
                permitted. <code className="font-mono">stdio</code> and Okta JWT passthrough are
                restricted to org-catalog servers only.
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">Name *</label>
                <input
                  type="text"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. PagerDuty Internal MCP"
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs"
                />
              </div>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Endpoint URL (HTTPS) *
                </label>
                <input
                  type="url"
                  required
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                  placeholder="https://mcp-pagerduty.corp.internal/mcp"
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs"
                />
              </div>

              <div className="grid grid-cols-3 gap-2.5">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Transport
                  </label>
                  <select
                    value={transport}
                    onChange={(e) => setTransport(e.target.value as McpTransport)}
                    className="w-full rounded-lg border border-slate-300 px-2 py-1.5 text-xs"
                  >
                    <option value="streamable_http">streamable_http</option>
                    <option value="sse">sse</option>
                  </select>
                </div>

                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Auth Mode
                  </label>
                  <select
                    value={authMode}
                    onChange={(e) => setAuthMode(e.target.value as "user_secret" | "none")}
                    className="w-full rounded-lg border border-slate-300 px-2 py-1.5 text-xs"
                  >
                    <option value="user_secret">Per-User Secret</option>
                    <option value="none">None</option>
                  </select>
                </div>

                <div>
                  <label className="mb-1 block text-xs font-semibold text-slate-700">
                    Visibility
                  </label>
                  <select
                    value={visibility}
                    onChange={(e) => setVisibility(e.target.value as "private" | "org_wide")}
                    className="w-full rounded-lg border border-slate-300 px-2 py-1.5 text-xs"
                  >
                    <option value="private">Private</option>
                    <option value="org_wide">Org-Wide</option>
                  </select>
                </div>
              </div>

              {createError && (
                <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                  {createError}
                </div>
              )}

              <div className="flex justify-end gap-2 border-t border-slate-100 pt-3">
                <button
                  type="button"
                  onClick={() => setAddOpen(false)}
                  className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={creating}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {creating ? "Registering..." : "Register MCP Server"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Per-User Encrypted Secret Modal */}
      {secretTarget && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/45 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-labelledby="secret-modal-title"
          onClick={() => setSecretTarget(null)}
        >
          <div
            className="w-full max-w-md rounded-xl border border-slate-200 bg-white shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4">
              <div className="flex items-center gap-2">
                <KeyIcon className="h-4 w-4 text-indigo-600" />
                <h2 id="secret-modal-title" className="text-sm font-bold text-slate-900">
                  Personal Credential: {secretTarget.name}
                </h2>
              </div>
              <button
                type="button"
                onClick={() => setSecretTarget(null)}
                className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
              >
                <CloseIcon className="h-4 w-4" />
              </button>
            </div>

            <form onSubmit={(e) => void handleSaveSecret(e)} className="space-y-4 p-5">
              <p className="text-xs leading-relaxed text-slate-600">
                Your token is encrypted with AES-256-GCM bound to your Okta subject and this server.
                It is <strong>never echoed back</strong> and is never shared with other members in a
                shared room.
              </p>

              <div>
                <label className="mb-1 block text-xs font-semibold text-slate-700">
                  Bearer Token / API Secret
                </label>
                <input
                  type="password"
                  required
                  autoComplete="off"
                  value={secretValue}
                  onChange={(e) => setSecretValue(e.target.value)}
                  placeholder="Enter personal access token..."
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs"
                />
              </div>

              {secretError && (
                <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                  {secretError}
                </div>
              )}

              <div className="flex items-center justify-between border-t border-slate-100 pt-3">
                {secretTarget.has_user_credential ? (
                  <button
                    type="button"
                    onClick={() => {
                      void handleRemoveSecret(secretTarget);
                      setSecretTarget(null);
                    }}
                    className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-100"
                  >
                    Revoke Secret
                  </button>
                ) : (
                  <div />
                )}
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={() => setSecretTarget(null)}
                    className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                  >
                    Cancel
                  </button>
                  <button
                    type="submit"
                    disabled={savingSecret || !secretValue.trim()}
                    className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                  >
                    {savingSecret ? "Encrypting..." : "Save Secret"}
                  </button>
                </div>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
